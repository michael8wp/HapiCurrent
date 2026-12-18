"""Pure paper-risk evaluation; decisions do not reserve or mutate portfolio state."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import ROUND_FLOOR, Decimal

from backend.strategy import TIMEFRAME_SECONDS, max_signal_age_candles
from contracts import (
    RiskEvaluationContext,
    RiskEvaluationRequest,
    RiskEvaluationResult,
    RiskPolicy,
)


@dataclass(frozen=True)
class StopPolicy:
    """Host policy in percentage points, independent of the plugin and v1 preview payload."""
    default_stop_pct: Decimal = Decimal("10")

    def __post_init__(self) -> None:
        pct = self.default_stop_pct
        if not isinstance(pct, Decimal) or not pct.is_finite() or not 0 < pct < 100:
            raise ValueError("default_stop_pct must be a Decimal between 0 and 100 exclusive")

    def fallback_long_stop(self, entry: Decimal, exits: dict | None) -> Decimal | None:
        """Never substitute a default for an unresolved declared stop or manual input."""
        if exits is None:
            return None
        rule = exits.get("stop_loss")
        if rule is not None and rule != {} and not (isinstance(rule, dict) and rule.get("none") is True):
            return None
        return entry * (Decimal(100) - self.default_stop_pct) / Decimal(100)


def _result(
    status: str,
    *,
    quantity: Decimal | None = None,
    code: str,
    message: str,
) -> RiskEvaluationResult:
    return RiskEvaluationResult(
        status=status,
        approved_quantity=quantity,
        reasons=[message],
        reason_codes=[code],
    )


def evaluate_risk(
    request: RiskEvaluationRequest | None,
    policy: RiskPolicy | None,
    context: RiskEvaluationContext | None,
    *,
    evaluated_at: datetime,
    plugin_exits: dict | None = None,
    stop_policy: StopPolicy = StopPolicy(),
) -> RiskEvaluationResult:
    """Evaluate one candidate with explicit policy, account, venue and time inputs."""
    if request is None or policy is None or context is None:
        return _result(
            "needs_input",
            code="MISSING_RISK_INPUT",
            message="Request, policy, and portfolio/venue context are required.",
        )
    if request.reference_price is None or request.quote_time is None:
        return _result(
            "needs_input",
            code="MISSING_REFERENCE_INPUT",
            message="A reference price and quote timestamp are required.",
        )
    if request.signal.side not in {"BUY", "SELL"}:
        return _result(
            "rejected",
            code="UNSUPPORTED_SIDE",
            message="Only spot BUY entries and SELL exits are supported.",
        )
    if request.signal.symbol not in policy.allowed_symbols:
        return _result(
            "rejected",
            code="PRODUCT_NOT_ALLOWED",
            message="The candidate product is not in the configured allowlist.",
        )
    if request.quote_currency != "USD":
        return _result(
            "rejected",
            code="QUOTE_CURRENCY_NOT_SUPPORTED",
            message="The configured v1 spot policy requires USD quote currency.",
        )
    if evaluated_at.tzinfo is None or request.quote_time.tzinfo is None:
        return _result(
            "needs_input",
            code="INVALID_QUOTE_TIME",
            message="Evaluation and quote timestamps must include a timezone.",
        )
    if request.signal.timestamp.tzinfo is None or request.signal.timestamp.utcoffset() is None:
        return _result(
            "needs_input",
            code="INVALID_SIGNAL_TIME",
            message="The signal timestamp must include a timezone.",
        )
    if request.signal.timestamp > evaluated_at:
        return _result(
            "rejected",
            code="FUTURE_SIGNAL",
            message="The signal timestamp is later than the evaluation time.",
        )
    # Signal age in candles of the signal's own timeframe: candles of that timeframe that closed after
    # the signal timestamp (0 until the next one closes). Strict (Kryso 2026-12-15): a maximum of N
    # candles accepts only age < N, so the default 1 accepts only age 0 and 2 accepts ages 0 and 1.
    seconds = TIMEFRAME_SECONDS.get(request.signal.timeframe)
    if seconds is not None:
        age = int(evaluated_at.timestamp() // seconds) - int(request.signal.timestamp.timestamp() // seconds)
        if age >= max_signal_age_candles(request.signal.strategy_id):
            return _result(
                "rejected",
                code="STALE_SIGNAL",
                message="The signal has reached or passed the strategy's maximum signal age in candles.",
            )
    quote_age = Decimal(str((evaluated_at - request.quote_time).total_seconds()))
    if quote_age < 0:
        return _result(
            "rejected",
            code="FUTURE_QUOTE",
            message="The quote timestamp is later than the evaluation time.",
        )
    if quote_age > policy.max_quote_age_seconds:
        return _result(
            "rejected",
            code="STALE_QUOTE",
            message="The quote exceeds the configured maximum age.",
        )
    if request.signal.side == "SELL":
        if request.requested_quantity is None:
            return _result(
                "needs_input",
                code="MISSING_EXIT_QUANTITY",
                message="A SELL exit must specify a quantity.",
            )
        if context.unreserved_quantity <= 0:
            return _result(
                "rejected",
                code="NO_UNRESERVED_HOLDINGS",
                message="No unreserved holdings are available to sell.",
            )
        raw_quantity = min(request.requested_quantity, context.unreserved_quantity)
        quantity = (
            raw_quantity / context.quantity_step
        ).to_integral_value(rounding=ROUND_FLOOR) * context.quantity_step
        if quantity < context.minimum_quantity:
            return _result(
                "rejected",
                code="BELOW_VENUE_MINIMUM",
                message="Rounded exit quantity is below the supplied venue minimum.",
            )
        codes = []
        if request.requested_quantity > context.unreserved_quantity:
            codes.append("SELL_CAPPED_TO_UNRESERVED")
        if quantity < raw_quantity:
            codes.append("ROUNDED_TO_VENUE_STEP")
        if not codes:
            codes.append("SELL_EXIT")
        return RiskEvaluationResult(
            status="approved",
            approved_quantity=quantity,
            reasons=["Exit is limited to supplied unreserved holdings."],
            reason_codes=codes,
        )

    # Only engine callers supply manifest exits. Raw preview requests still need a price.
    stop = request.stop_price
    if stop is None:
        stop = stop_policy.fallback_long_stop(request.reference_price, plugin_exits)
    if stop is None:
        return _result(
            "needs_input",
            code="MISSING_STOP_PRICE",
            message="A BUY candidate requires a stop price.",
        )
    if context.current_position_quantity > context.dust_threshold or context.pending_entry_for_symbol:
        return _result(
            "rejected",
            code="POSITION_ALREADY_OPEN",
            message="Adding to an existing or pending position is disabled.",
        )
    if context.open_positions_for_strategy >= policy.max_open_positions_per_strategy:
        return _result(
            "rejected",
            code="STRATEGY_POSITION_LIMIT",
            message="The strategy already has the maximum number of open positions.",
        )
    if context.open_positions_for_account >= policy.max_open_positions_per_account:
        return _result(
            "rejected",
            code="ACCOUNT_POSITION_LIMIT",
            message="The account already has the maximum number of open positions.",
        )

    entry = request.reference_price
    if stop >= entry:
        return _result(
            "rejected",
            code="INVALID_STOP_PRICE",
            message="A BUY stop must be below the entry reference.",
        )

    round_trip_cost = (
        entry * policy.entry_fee_rate
        + entry * policy.entry_slippage_rate
        + stop * policy.exit_fee_rate
        + stop * policy.stop_slippage_rate
    )
    stop_distance = entry - stop
    if stop_distance < policy.stop_cost_multiple * round_trip_cost:
        return _result(
            "rejected",
            code="STOP_DISTANCE_BELOW_COST_FLOOR",
            message="Stop distance is less than the configured multiple of round-trip costs.",
        )
    risk_per_unit = stop_distance + round_trip_cost
    risk_quantity = request.portfolio_equity * policy.per_trade_risk_fraction / risk_per_unit
    position_room = (
        request.portfolio_equity * policy.max_position_exposure_fraction
        - context.current_symbol_exposure
    )
    total_room = (
        request.portfolio_equity * policy.max_total_exposure_fraction
        - context.total_exposure
    )
    exposure_per_unit = entry * (Decimal("1") + policy.entry_fee_rate)
    cash_per_unit = entry * (
        Decimal("1") + policy.entry_fee_rate + policy.entry_slippage_rate
    )
    caps = {
        "RISK_BUDGET_LIMIT": risk_quantity,
        "POSITION_EXPOSURE_LIMIT": max(Decimal("0"), position_room / exposure_per_unit),
        "TOTAL_EXPOSURE_LIMIT": max(Decimal("0"), total_room / exposure_per_unit),
        "AVAILABLE_CASH_LIMIT": context.available_cash / cash_per_unit,
    }
    limiting_quantity = min(caps.values())
    if request.requested_quantity is not None:
        limiting_quantity = min(limiting_quantity, request.requested_quantity)
    if limiting_quantity <= 0:
        return _result(
            "rejected",
            code="NO_APPROVABLE_QUANTITY",
            message="Risk, exposure, or available-cash limits leave no positive size.",
        )

    step = context.quantity_step
    quantity = (limiting_quantity / step).to_integral_value(rounding=ROUND_FLOOR) * step
    if quantity < context.minimum_quantity:
        return _result(
            "rejected",
            code="BELOW_VENUE_MINIMUM",
            message="Rounded quantity is below the supplied venue minimum.",
        )
    binding = [code for code, cap in caps.items() if cap == limiting_quantity]
    codes = binding or ["RISK_EVALUATED"]
    if request.stop_price is None:
        codes.append(f"DEFAULT_STOP_{stop_policy.default_stop_pct.normalize():f}_PCT")
    if quantity < limiting_quantity:
        codes.append("ROUNDED_TO_VENUE_STEP")
    return RiskEvaluationResult(
        status="approved",
        approved_quantity=quantity,
        reasons=["Approved under the supplied paper policy and account context."],
        reason_codes=codes,
    )
