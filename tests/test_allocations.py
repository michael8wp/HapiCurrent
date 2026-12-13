import unittest
from typing import Any

from backend import allocations


class AllocationTests(unittest.TestCase):
    def test_prompt_only_for_unfunded_independent_growth(self):

        cases = [
            # target, actual, outstanding target increase due to growth, prompt
            (1200, 1000, 200, 200),  # growth alone
            (1000, 700, 0, None),    # trading loss only
            (1200, 700, 200, 200),   # mixed; never suggest covering the loss
            (1200, 1150, 200, 50),   # cap at actual shortfall
            (1200, 900, None, None), # uncertain attribution
            (1000, 1000, 0, None),
            (1000, 1200, 100, None),
            (1200, 900, 0, None),    # prior growth already funded
        ]
        for target, actual, growth, expected in cases:
            with self.subTest(target=target, actual=actual, growth=growth):
                self.assertEqual(allocations.weekly_prompt_units(
                    target_units=target, actual_units=actual,
                    outstanding_growth_units=growth, enabled=True), expected)
        self.assertIsNone(allocations.weekly_prompt_units(target_units=1200, actual_units=700,
                                             outstanding_growth_units=200, enabled=False))

    def test_rejects_bad_valuation_inputs(self):
        args: dict[str, Any] = dict(target_units=100, actual_units=50, outstanding_growth_units=20, enabled=True)
        for key, value in (("target_units", 100.0), ("actual_units", True),
                           ("outstanding_growth_units", -1), ("enabled", "false")):
            with self.subTest(key=key), self.assertRaises(ValueError):
                bad: dict[str, Any] = {**args, key: value}
                allocations.weekly_prompt_units(**bad)

    def test_parent_total_counts_free_and_held_units_once_per_asset(self):
        usd = allocations.AssetAllocation("USD", 2, 600, 50, (
            allocations.BotShare("a", 200, 25), allocations.BotShare("b", 100, 25)))
        self.assertEqual(usd.total_units, 1000)
        self.assertEqual(usd.allocated_units, 350)
        self.assertEqual(usd.reserved_units, 100)
        self.assertEqual(usd.parent_free_units, 600)
        self.assertEqual(usd.bot_free_units("a"), 200)
        with self.assertRaises(KeyError):
            usd.bot_free_units("unknown")

    def test_duplicate_bots_and_invalid_quantities_rejected(self):
        a = allocations.BotShare("a", 1, 0)
        self.assertRaises(ValueError, allocations.AssetAllocation, "USD", 2, 0, 0, (a, a))
        self.assertRaises(ValueError, allocations.AssetAllocation, "USD", 2, -1, 0, ())
        self.assertRaises(ValueError, allocations.AssetAllocation, "", 2, 0, 0, ())
        self.assertRaises(ValueError, allocations.BotShare, "a", 1, -1)
        self.assertRaises(ValueError, allocations.BotShare, "", 1, 0)
