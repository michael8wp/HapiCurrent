from datetime import datetime, timezone
from decimal import Decimal
import unittest

from backend.paper_portfolio import PaperPortfolioState
from backend.risk import evaluate_risk
from contracts import (
    PaperBalance,
    PaperPortfolioSnapshot,
    RiskEvaluationContext,
    RiskEvaluationRequest,
    RiskPolicy,
    StrategySignal,
)

NOW = datetime(2026, 12, 7, 12, 0, 0, tzinfo=timezone.utc)


def make_request(**overrides):
    values = {
        "signal": StrategySignal(
            strategy_id="xrp-example",
            symbol="XRP-USD",
            side="BUY",
            timestamp="2026-12-07T12:00:00Z",
            timeframe="1h",
        ),
        "quote_currency": "USD",
        "portfolio_equity": Decimal("1000"),
        "reference_price": Decimal("1.00"),
        "stop_price": Decimal("0.90"),
        "requested_quantity": Decimal("300"),
        "quote_time": "2026-12-07T12:00:00Z",
    }
    values.update(overrides)
    return RiskEvaluationRequest(**values)


def make_policy(**overrides):
    values = {
        "allowed_symbols": ["XRP-USD"],
        "per_trade_risk_fraction": Decimal("0.03"),
        "max_position_exposure_fraction": Decimal("0.25"),
        "max_total_exposure_fraction": Decimal("0.50"),
        "max_open_positions_per_strategy": 1,
        "max_open_positions_per_account": 2,
        "entry_fee_rate": Decimal("0.004"),
        "exit_fee_rate": Decimal("0.004"),
        "entry_slippage_rate": Decimal("0.0005"),
        "stop_slippage_rate": Decimal("0.001"),
        "stop_cost_multiple": Decimal("3"),
        "max_quote_age_seconds": 5,
    }
    values.update(overrides)
    return RiskPolicy(**values)


def make_context(**overrides):
    values = {
        "available_cash": Decimal("1000"),
        "current_symbol_exposure": Decimal("0"),
        "total_exposure": Decimal("0"),
        "open_positions_for_strategy": 0,
        "open_positions_for_account": 0,
        "current_position_quantity": Decimal("0"),
        "pending_entry_for_symbol": False,
        "unreserved_quantity": Decimal("0"),
        "quantity_step": Decimal("0.01"),
        "minimum_quantity": Decimal("0.01"),
        "dust_threshold": Decimal("0.001"),
    }
    values.update(overrides)
    return RiskEvaluationContext(**values)


class RiskEvaluationTests(unittest.TestCase):
    def test_buy_size_uses_decimal_budget_exposure_cap_and_venue_step(self):
        request = RiskEvaluationRequest(
            signal=StrategySignal(
                strategy_id="xrp-example",
                symbol="XRP-USD",
                side="BUY",
                timestamp="2026-12-07T12:00:00Z",
                timeframe="1h",
            ),
            quote_currency="USD",
            portfolio_equity=Decimal("1000"),
            reference_price=Decimal("1.00"),
            stop_price=Decimal("0.90"),
            requested_quantity=Decimal("300"),
            quote_time="2026-12-07T12:00:00Z",
        )
        policy = RiskPolicy(
            allowed_symbols=["XRP-USD"],
            per_trade_risk_fraction=Decimal("0.03"),
            max_position_exposure_fraction=Decimal("0.25"),
            max_total_exposure_fraction=Decimal("0.50"),
            max_open_positions_per_strategy=1,
            max_open_positions_per_account=2,
            entry_fee_rate=Decimal("0.004"),
            exit_fee_rate=Decimal("0.004"),
            entry_slippage_rate=Decimal("0.0005"),
            stop_slippage_rate=Decimal("0.001"),
            stop_cost_multiple=Decimal("3"),
            max_quote_age_seconds=5,
        )
        context = RiskEvaluationContext(
            available_cash=Decimal("1000"),
            current_symbol_exposure=Decimal("0"),
            total_exposure=Decimal("0"),
            open_positions_for_strategy=0,
            open_positions_for_account=0,
            current_position_quantity=Decimal("0"),
            pending_entry_for_symbol=False,
            unreserved_quantity=Decimal("0"),
            quantity_step=Decimal("0.01"),
            minimum_quantity=Decimal("0.01"),
            dust_threshold=Decimal("0.001"),
        )

        result = evaluate_risk(
            request,
            policy,
            context,
            evaluated_at=datetime(2026, 12, 7, 12, 0, 0, tzinfo=timezone.utc),
        )

        self.assertEqual(result.status, "approved")
        self.assertEqual(result.approved_quantity, Decimal("249.00"))
        self.assertIn("POSITION_EXPOSURE_LIMIT", result.reason_codes)

    def test_buy_rejects_existing_position_above_dust(self):
        request = RiskEvaluationRequest(
            signal=StrategySignal(
                strategy_id="xrp-example",
                symbol="XRP-USD",
                side="BUY",
                timestamp="2026-12-07T12:00:00Z",
                timeframe="1h",
            ),
            quote_currency="USD",
            portfolio_equity=Decimal("1000"),
            reference_price=Decimal("1.00"),
            stop_price=Decimal("0.90"),
            requested_quantity=Decimal("300"),
            quote_time="2026-12-07T12:00:00Z",
        )
        policy = RiskPolicy(
            allowed_symbols=["XRP-USD"],
            per_trade_risk_fraction=Decimal("0.03"),
            max_position_exposure_fraction=Decimal("0.25"),
            max_total_exposure_fraction=Decimal("0.50"),
            max_open_positions_per_strategy=1,
            max_open_positions_per_account=2,
            entry_fee_rate=Decimal("0.004"),
            exit_fee_rate=Decimal("0.004"),
            entry_slippage_rate=Decimal("0.0005"),
            stop_slippage_rate=Decimal("0.001"),
            stop_cost_multiple=Decimal("3"),
            max_quote_age_seconds=5,
        )
        context = RiskEvaluationContext(
            available_cash=Decimal("1000"),
            current_symbol_exposure=Decimal("1"),
            total_exposure=Decimal("1"),
            open_positions_for_strategy=1,
            open_positions_for_account=1,
            current_position_quantity=Decimal("0.0011"),
            pending_entry_for_symbol=False,
            unreserved_quantity=Decimal("0"),
            quantity_step=Decimal("0.01"),
            minimum_quantity=Decimal("0.01"),
            dust_threshold=Decimal("0.001"),
        )
        result = evaluate_risk(
            request,
            policy,
            context,
            evaluated_at=datetime(2026, 12, 7, 12, 0, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(result.status, "rejected")
        self.assertIn("POSITION_ALREADY_OPEN", result.reason_codes)
    def test_sell_exit_uses_only_unreserved_quantity_not_entry_limits(self):
        request = RiskEvaluationRequest(
            signal=StrategySignal(
                strategy_id="xrp-example",
                symbol="XRP-USD",
                side="SELL",
                timestamp="2026-12-07T12:00:00Z",
                timeframe="1h",
            ),
            quote_currency="USD",
            portfolio_equity=Decimal("1000"),
            reference_price=Decimal("1.00"),
            requested_quantity=Decimal("2"),
            quote_time="2026-12-07T12:00:00Z",
        )
        policy = RiskPolicy(
            allowed_symbols=["XRP-USD"],
            per_trade_risk_fraction=Decimal("0.03"),
            max_position_exposure_fraction=Decimal("0.25"),
            max_total_exposure_fraction=Decimal("0.50"),
            max_open_positions_per_strategy=1,
            max_open_positions_per_account=2,
            entry_fee_rate=Decimal("0.004"),
            exit_fee_rate=Decimal("0.004"),
            entry_slippage_rate=Decimal("0.0005"),
            stop_slippage_rate=Decimal("0.001"),
            stop_cost_multiple=Decimal("3"),
            max_quote_age_seconds=5,
        )
        context = RiskEvaluationContext(
            available_cash=Decimal("0"),
            current_symbol_exposure=Decimal("1000"),
            total_exposure=Decimal("1000"),
            open_positions_for_strategy=1,
            open_positions_for_account=2,
            current_position_quantity=Decimal("2"),
            pending_entry_for_symbol=False,
            unreserved_quantity=Decimal("1.257"),
            quantity_step=Decimal("0.01"),
            minimum_quantity=Decimal("0.01"),
            dust_threshold=Decimal("0.001"),
        )
        result = evaluate_risk(
            request,
            policy,
            context,
            evaluated_at=datetime(2026, 12, 7, 12, 0, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(result.status, "approved")
        self.assertEqual(result.approved_quantity, Decimal("1.25"))
        self.assertIn("SELL_CAPPED_TO_UNRESERVED", result.reason_codes)

    def test_plugin_default_sizes_like_explicit_ten_percent_stop(self):
        policy = make_policy(per_trade_risk_fraction=Decimal("0.01"))
        request = make_request(reference_price=Decimal("2.50"), stop_price=None)
        expected = evaluate_risk(make_request(reference_price=Decimal("2.50"), stop_price=Decimal("2.25")),
                                 policy, make_context(), evaluated_at=NOW)
        self.assertIn("RISK_BUDGET_LIMIT", expected.reason_codes)
        for exits in ({}, {"stop_loss": {"none": True}}):
            result = evaluate_risk(request, policy, make_context(), evaluated_at=NOW, plugin_exits=exits)
            self.assertEqual(result.approved_quantity, expected.approved_quantity)
            self.assertIn("DEFAULT_STOP_10_PCT", result.reason_codes)
        self.assertIsNone(request.stop_price)

    def test_engine_policy_controls_fallback_not_manifest(self):
        from backend.risk import StopPolicy
        policy = make_policy(per_trade_risk_fraction=Decimal("0.01"))
        expected = evaluate_risk(make_request(stop_price=Decimal("0.85")), policy, make_context(), evaluated_at=NOW)
        result = evaluate_risk(make_request(stop_price=None), policy, make_context(), evaluated_at=NOW,
                               plugin_exits={"stop_loss": {"none": True}, "default_stop_pct": 1},
                               stop_policy=StopPolicy(Decimal("15")))
        self.assertEqual(result.approved_quantity, expected.approved_quantity)
        self.assertIn("DEFAULT_STOP_15_PCT", result.reason_codes)
        for invalid in ("0", "100", "-1", "NaN", "Infinity"):
            with self.assertRaises(ValueError):
                StopPolicy(Decimal(invalid))

    def test_default_never_replaces_declared_or_explicit_stop(self):
        missing = evaluate_risk(make_request(stop_price=None), make_policy(), make_context(),
                                evaluated_at=NOW, plugin_exits={"stop_loss": {"type": "atr"}})
        self.assertIn("MISSING_STOP_PRICE", missing.reason_codes)
        tight = evaluate_risk(make_request(stop_price=Decimal("0.999")), make_policy(), make_context(),
                              evaluated_at=NOW, plugin_exits={})
        self.assertIn("STOP_DISTANCE_BELOW_COST_FLOOR", tight.reason_codes)

    def test_missing_stop_is_reported_as_needs_input(self):
        result = evaluate_risk(
            make_request(stop_price=None),
            make_policy(),
            make_context(),
            evaluated_at=NOW,
        )
        self.assertEqual(result.status, "needs_input")
        self.assertIn("MISSING_STOP_PRICE", result.reason_codes)

    def test_stop_distance_below_cost_floor_is_rejected(self):
        result = evaluate_risk(
            make_request(stop_price=Decimal("0.99")),
            make_policy(),
            make_context(),
            evaluated_at=NOW,
        )
        self.assertEqual(result.status, "rejected")
        self.assertIn("STOP_DISTANCE_BELOW_COST_FLOOR", result.reason_codes)

    def test_quote_age_exactly_five_seconds_is_accepted(self):
        result = evaluate_risk(
            make_request(quote_time=datetime(2026, 12, 7, 11, 59, 55, tzinfo=timezone.utc)),
            make_policy(),
            make_context(),
            evaluated_at=NOW,
        )
        self.assertEqual(result.status, "approved")

    def test_quote_older_than_five_seconds_is_rejected(self):
        result = evaluate_risk(
            make_request(quote_time=datetime(2026, 12, 7, 11, 59, 54, tzinfo=timezone.utc)),
            make_policy(),
            make_context(),
            evaluated_at=NOW,
        )
        self.assertEqual(result.status, "rejected")
        self.assertIn("STALE_QUOTE", result.reason_codes)

    def test_requested_quantity_is_a_cap(self):
        result = evaluate_risk(
            make_request(requested_quantity=Decimal("10")),
            make_policy(),
            make_context(),
            evaluated_at=NOW,
        )
        self.assertEqual(result.status, "approved")
        self.assertEqual(result.approved_quantity, Decimal("10"))

    def test_non_finite_risk_inputs_are_rejected_by_contracts(self):
        with self.assertRaises(ValueError):
            make_request(reference_price=Decimal("NaN"))
        with self.assertRaises(ValueError):
            make_policy(entry_fee_rate=Decimal("Infinity"))
        with self.assertRaises(ValueError):
            make_context(available_cash=Decimal("-1"))

    def test_risk_evaluation_does_not_mutate_paper_portfolio_state(self):
        state = PaperPortfolioState()
        state.replace_snapshot(
            PaperPortfolioSnapshot(
                mode="paper",
                as_of=NOW,
                cash_balances=[PaperBalance(asset="USD", available=1000, locked=0)],
                positions=[],
                valuation_currency="USD",
                total_equity=1000,
            )
        )
        before = state.get_snapshot()

        evaluate_risk(make_request(), make_policy(), make_context(), evaluated_at=NOW)

        self.assertEqual(state.get_snapshot(), before)

    def test_venue_step_rounding_below_minimum_is_rejected(self):
        result = evaluate_risk(
            make_request(requested_quantity=Decimal("0.005")),
            make_policy(),
            make_context(),
            evaluated_at=NOW,
        )
        self.assertEqual(result.status, "rejected")
        self.assertIn("BELOW_VENUE_MINIMUM", result.reason_codes)

    def test_account_position_limit_rejects_new_entry(self):
        result = evaluate_risk(
            make_request(),
            make_policy(),
            make_context(open_positions_for_account=2),
            evaluated_at=NOW,
        )
        self.assertEqual(result.status, "rejected")
        self.assertIn("ACCOUNT_POSITION_LIMIT", result.reason_codes)

    def test_unreserved_quantity_cannot_exceed_position_quantity(self):
        with self.assertRaises(ValueError):
            make_context(
                current_position_quantity=Decimal("1"),
                unreserved_quantity=Decimal("1.01"),
            )

    def test_risk_evaluation_is_deterministic(self):
        args = (make_request(), make_policy(), make_context())
        first = evaluate_risk(*args, evaluated_at=NOW)
        second = evaluate_risk(*args, evaluated_at=NOW)
        self.assertEqual(first.model_dump(mode="json"), second.model_dump(mode="json"))


if __name__ == "__main__":
    unittest.main()
