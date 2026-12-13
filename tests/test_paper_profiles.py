import json
import unittest
from dataclasses import replace
from decimal import localcontext
from pathlib import Path

from backend.allocations import AssetAllocation
from backend.capabilities import Action, Grant, PaperProfile, Scope, Unresolved
from backend.exchange_evidence import normalize
from backend.paper_profiles import PaperMarket, allocation_status
from backend.time_us import Instant


FIXTURES = Path(__file__).parent / "fixtures" / "exchanges"


def sample(name):
    return (FIXTURES / (name + ".json")).read_text(encoding="utf-8")


def setup(venue, mutate=None):
    data = json.loads(sample(venue + "_product"))
    if mutate:
        mutate(data["payload"])
    raw = json.dumps(data)
    product = normalize(raw)
    scope = Scope(product.family, "parent", "portfolio", "bot", "key-ref")
    market = PaperMarket(raw, base_scale=8)
    now = product.observed
    grant = Grant(True, now, Instant(now.unix_us + 100))
    assert product.instrument is not None
    buy = Action("product", product.instrument, "limit.buy")
    profile = PaperProfile(scope, {buy}, {buy}, {buy: grant})
    return market, profile, scope, now, buy


class PaperMarketTests(unittest.TestCase):
    def test_one_request_two_native_price_grids(self):
        with localcontext() as ctx:
            ctx.prec = 2
            for venue, expected in (("coinbase", "permitted"), ("kraken", "price_step")):
                market, profile, scope, now, buy = setup(venue)
                status = market.limit(profile, scope, buy, now, price="47831.14", size="0.001")
                self.assertEqual(status.reason, expected)
                self.assertEqual(status.available, venue == "coinbase")
                self.assertEqual(status.source, "simulated")
                self.assertEqual(status.evidence_state, "granted")
                self.assertTrue(market.limit(profile, scope, buy, now, price="47831.10", size="0.001").available)

    def test_distinct_minimum_cost_size_precision_and_maximum(self):
        cases = [("kraken", "50000", "0.00005", "minimum_base"),
                 ("kraken", "1000", "0.00049", "minimum_cost"),
                 ("kraken", "1000", "0.00050", "permitted"),
                 ("coinbase", "1000", "0.00050", "minimum_quote"),
                 ("coinbase", "1000", "0.001", "permitted"),
                 ("coinbase", "1000", "3401", "maximum_base"),
                 ("coinbase", "100000", "2000", "maximum_quote"),
                 ("kraken", "50000", "0.001000001", "lot_precision"),
                 ("coinbase", "50000", "0.001000001", "base_step")]
        for venue, price, size, expected in cases:
            with self.subTest(venue=venue, expected=expected):
                market, profile, scope, now, buy = setup(venue)
                self.assertEqual(market.limit(profile, scope, buy, now, price=price, size=size).reason, expected)

    def test_product_restrictions_narrow_but_never_supply_authority(self):
        for flag in ("view_only", "cancel_only", "auction_mode", "is_disabled", "trading_disabled"):
            market, p, s, now, buy = setup("coinbase", lambda row: row.update({flag: True}))
            self.assertEqual(market.limit(p, s, buy, now, price="50000", size="1").reason, flag)
        market, p, s, now, buy = setup("coinbase", lambda row: row.pop("cancel_only"))
        self.assertEqual(market.limit(p, s, buy, now, price="50000", size="1").reason, "rules_unknown")
        p.refresh(s, 1, {})
        self.assertEqual(market.limit(p, s, buy, now, price="50000", size="1").reason, "unknown")

    def test_venue_modes_and_unknown_status(self):
        for venue in ("coinbase", "kraken"):
            for mode, expected in (("limit_only", "permitted"), ("post_only", "post_only"),
                                   ("cancel_only", "cancel_only"), ("offline", "offline"),
                                   ("future_mode", "rules_unknown")):
                def change(row):
                    if venue == "kraken":
                        row["result"]["XXBTZUSD"]["status"] = mode
                    elif mode.endswith("_only"):
                        row[mode] = True
                    else:
                        row["status"] = mode
                market, p, s, now, buy = setup(venue, change)
                with self.subTest(venue=venue, mode=mode):
                    result = market.limit(p, s, buy, now, price="50000", size="1")
                    self.assertEqual(result.reason, expected)
                    if mode == "post_only":
                        self.assertTrue(market.limit(p, s, buy, now, price="50000", size="1", post_only=True).available)

    def test_exact_scope_caps_and_expiration(self):
        market, p, s, now, buy = setup("kraken")
        p.set_limit(buy, 100000)
        kwargs = dict(price="50000", size="0.001")
        self.assertTrue(market.limit(p, s, buy, now, **kwargs).available)
        self.assertEqual(market.limit(p, s, buy, now, price="50000", size="0.00100001").reason, "unit_limit")
        self.assertEqual(market.limit(p, s, buy, Instant(now.unix_us + 100), **kwargs).reason, "stale")
        self.assertFalse(market.limit(p, replace(s, bot="other"), buy, now, **kwargs).available)
        self.assertFalse(setup("coinbase")[0].limit(p, s, buy, now, **kwargs).available)
        earlier = Instant(now.unix_us - 1)
        p.refresh(s, 1, {buy: Grant(True, earlier, Instant(now.unix_us + 1))})
        self.assertEqual(market.limit(p, s, buy, earlier, **kwargs).reason, "rules_not_yet_observed")

    def test_invalid_inputs_are_not_rounded_or_coerced(self):
        market, p, s, now, buy = setup("coinbase")
        for token in json.loads('[true, 1.5, "-1", "0", "1.0e3", "NaN", "1/2"]'):
            with self.assertRaises(ValueError):
                market.limit(p, s, buy, now, price="50000", size=token)
        for name in ("coinbase_accounts", "kraken_permissions", "kraken_book", "coinbase_fills"):
            with self.assertRaises(ValueError):
                PaperMarket(sample(name), base_scale=8)

    def test_unreviewed_kraken_lot_is_not_a_base_unit(self):
        for key, value in (("lot_multiplier", 2), ("lot_multiplier", True), ("lot", "contract"),
                           ("aclass_base", "other"), ("aclass_quote", "other")):
            with self.subTest(key=key), self.assertRaises(ValueError):
                setup("kraken", lambda row: row["result"]["XXBTZUSD"].update({key: value}))


class AllocationPreviewTests(unittest.TestCase):
    def test_asset_permission_is_independent_of_pair_and_balance_examples(self):
        for venue, fixture, asset in (("coinbase", "coinbase_accounts", "USDC"),
                                      ("kraken", "kraken_balances", "ZUSD")):
            self.assertIn(asset, {r["asset"] for r in normalize(sample(fixture)).rows})
            market, _, scope, now, buy = setup(venue)
            grant = Grant(True, now, Instant(now.unix_us + 100))
            allocate = Action("asset", asset, "allocate")
            actions = {buy, allocate}
            p = PaperProfile(scope, actions, actions, {buy: grant})
            args = dict(parent_account="parent", holding=AssetAllocation(asset, 2, 5, 7, ()), units=5)
            self.assertEqual(allocation_status(p, scope, now, **args).reason, "unknown")
            p.refresh(scope, 1, {allocate: grant})
            self.assertFalse(market.limit(p, scope, buy, now, price="50000", size="1").available)
            result = allocation_status(p, scope, now, **args)
            self.assertTrue(result.available)
            self.assertEqual(result.source, "simulated")
            args["holding"] = AssetAllocation("ETH", 2, 5, 7, ())
            self.assertFalse(allocation_status(p, scope, now, **args).available)

    def test_only_free_parent_units_within_scope_and_caps(self):
        _, _, scope, now, _ = setup("coinbase")
        action = Action("asset", "USD", "allocate")
        end = Instant(now.unix_us + 100)
        p = PaperProfile(scope, {action}, {action}, {action: Grant(True, now, end, 6)})
        holding = AssetAllocation("USD", 2, 5, 7, ())

        def check(units, account="parent", target=scope, at=now):
            return allocation_status(p, target, at, parent_account=account, holding=holding, units=units)

        self.assertTrue(check(5).available)
        self.assertEqual(check(6).reason, "insufficient_free_units")
        self.assertEqual(check(7).reason, "unit_limit")
        self.assertFalse(check(1, "other").available)
        self.assertFalse(check(1, target=replace(scope, bot="other")).available)
        self.assertEqual(check(1, at=end).reason, "stale")
        p.set_limit(action, 3)
        self.assertEqual(check(4).reason, "unit_limit")
        p.set_disabled(action, True)
        self.assertEqual(check(1).reason, "locally_disabled")
        p.refresh(scope, 1, {action: Unresolved("not_exposed", now, end)})
        self.assertEqual(check(1).reason, "not_exposed")
        for units in (0, -1, True, 1.5):
            with self.assertRaises(ValueError):
                check(units)
