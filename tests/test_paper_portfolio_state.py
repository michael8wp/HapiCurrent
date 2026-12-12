import json
import unittest

from backend.paper_portfolio import PaperPortfolioState
from contracts import PaperPortfolioSnapshot


class PaperPortfolioStateTests(unittest.TestCase):
    def test_new_state_has_no_snapshot_or_fabricated_balances(self):
        state = PaperPortfolioState()

        self.assertIsNone(state.get_snapshot())

    def test_replacing_snapshot_produces_a_deterministic_paper_state(self):
        state = PaperPortfolioState()
        snapshot = {
            "mode": "paper",
            "as_of": "2026-12-07T12:00:00Z",
            "cash_balances": [{"asset": "USD", "available": 250, "locked": 0}],
            "positions": [],
            "valuation_currency": "USD",
            "total_equity": None,
        }

        state.replace_snapshot(snapshot)

        self.assertEqual(state.get_snapshot().model_dump(mode="json"), snapshot)

    def test_invalid_snapshot_is_rejected_without_changing_state(self):
        state = PaperPortfolioState()
        invalid_snapshot = {
            "mode": "live",
            "as_of": "2026-12-07T12:00:00Z",
            "cash_balances": [],
            "positions": [],
        }

        with self.assertRaises(ValueError):
            state.replace_snapshot(invalid_snapshot)
        self.assertIsNone(state.get_snapshot())

    def test_state_is_isolated_between_service_instances(self):
        first = PaperPortfolioState()
        second = PaperPortfolioState()
        first.replace_snapshot({
            "mode": "paper",
            "as_of": "2026-12-07T12:00:00Z",
            "cash_balances": [{"asset": "USD", "available": 250, "locked": 0}],
            "positions": [],
            "valuation_currency": "USD",
            "total_equity": None,
        })

        self.assertEqual(first.get_snapshot().cash_balances[0].available, 250)
        self.assertIsNone(second.get_snapshot())

    def test_snapshot_from_state_round_trips_as_json(self):
        state = PaperPortfolioState()
        state.replace_snapshot({
            "mode": "paper",
            "as_of": "2026-12-07T12:00:00Z",
            "cash_balances": [{"asset": "USD", "available": 250, "locked": 0}],
            "positions": [],
            "valuation_currency": "USD",
            "total_equity": None,
        })

        snapshot = state.get_snapshot()
        encoded = snapshot.model_dump_json()
        decoded = PaperPortfolioSnapshot.model_validate_json(encoded)

        self.assertEqual(json.loads(encoded), decoded.model_dump(mode="json"))


if __name__ == "__main__":
    unittest.main()
