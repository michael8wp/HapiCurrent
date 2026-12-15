"""Canonical typed contracts for active market data and future paper domains.

These models validate data shapes only; they do not implement execution.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

PositiveFinite = Annotated[float, Field(gt=0, allow_inf_nan=False)]
NonNegativeFinite = Annotated[float, Field(ge=0, allow_inf_nan=False)]
PositiveDecimal = Annotated[Decimal, Field(gt=0, allow_inf_nan=False)]
NonNegativeDecimal = Annotated[Decimal, Field(ge=0, allow_inf_nan=False)]
RateDecimal = Annotated[Decimal, Field(ge=0, le=1, allow_inf_nan=False)]
Timeframe = Literal["1m", "5m", "15m", "1h", "4h", "1d"]


class ContractModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class MarketProduct(ContractModel):
    id: str
    base_currency: str
    quote_currency: str
    display_name: str
    status: Literal["online"]


class MarketCandle(ContractModel):
    """Normalized public candle; `time` is Unix epoch seconds (UTC)."""

    time: int = Field(ge=0)
    open: PositiveFinite
    high: PositiveFinite
    low: PositiveFinite
    close: PositiveFinite
    volume: NonNegativeFinite

    @model_validator(mode="after")
    def check_ohlc_range(self) -> MarketCandle:
        if self.high < max(self.open, self.close):
            raise ValueError("high must be at least open and close")
        if self.low > min(self.open, self.close):
            raise ValueError("low must be at most open and close")
        return self


class CandleSeries(ContractModel):
    exchange: Literal["coinbase"]
    symbol: str
    timeframe: Timeframe
    candles: list[MarketCandle]


class MarketTickerData(ContractModel):
    """Latest-trade ticker payload; it is not an OHLC candle."""

    exchange: Literal["coinbase"]
    symbol: str
    price: PositiveFinite
    last_size: NonNegativeFinite
    best_bid: PositiveFinite | None
    best_ask: PositiveFinite | None
    side: Literal["buy", "sell"] | None
    time: datetime
    trade_id: int | None = Field(ge=0)
    sequence: int | None = Field(ge=0)


class MarketTickerEvent(ContractModel):
    type: Literal["market.ticker"]
    data: MarketTickerData


class StrategySignal(ContractModel):
    """Strategy output before risk evaluation; no execution is implied."""

    strategy_id: str
    symbol: str
    side: Literal["BUY", "SELL", "HOLD"]
    timestamp: datetime
    timeframe: Timeframe
    entry_price: PositiveFinite | None = None
    # COR-02 follow-up (Kryso 2026-12-15): stable ID of the originating signal; None for external signals.
    signal_id: str | None = None


class RiskEvaluationRequest(ContractModel):
    """Validated candidate; prices/equity use quote currency, size uses base units."""

    signal: StrategySignal
    quote_currency: str
    portfolio_equity: PositiveDecimal
    reference_price: PositiveDecimal | None = None
    stop_price: PositiveDecimal | None = None
    requested_quantity: PositiveDecimal | None = None
    quote_time: datetime | None = None


class RiskPolicy(ContractModel):
    """Explicit paper-risk policy; no financial defaults are supplied here."""

    allowed_symbols: list[str] = Field(min_length=1)
    per_trade_risk_fraction: RateDecimal
    max_position_exposure_fraction: RateDecimal
    max_total_exposure_fraction: RateDecimal
    max_open_positions_per_strategy: int = Field(ge=1)
    max_open_positions_per_account: int = Field(ge=1)
    entry_fee_rate: RateDecimal
    exit_fee_rate: RateDecimal
    entry_slippage_rate: RateDecimal
    stop_slippage_rate: RateDecimal
    stop_cost_multiple: PositiveDecimal
    max_quote_age_seconds: PositiveDecimal

    @model_validator(mode="after")
    def symbols_are_unique(self) -> RiskPolicy:
        if len(set(self.allowed_symbols)) != len(self.allowed_symbols):
            raise ValueError("allowed_symbols must be unique")
        return self


class RiskEvaluationContext(ContractModel):
    """Read-only account/venue inputs required for one deterministic decision."""

    available_cash: NonNegativeDecimal
    current_symbol_exposure: NonNegativeDecimal
    total_exposure: NonNegativeDecimal
    open_positions_for_strategy: int = Field(ge=0)
    open_positions_for_account: int = Field(ge=0)
    current_position_quantity: NonNegativeDecimal
    pending_entry_for_symbol: bool
    unreserved_quantity: NonNegativeDecimal
    quantity_step: PositiveDecimal
    minimum_quantity: PositiveDecimal
    dust_threshold: NonNegativeDecimal

    @model_validator(mode="after")
    def unreserved_does_not_exceed_position(self) -> RiskEvaluationContext:
        if self.unreserved_quantity > self.current_position_quantity:
            raise ValueError("unreserved_quantity cannot exceed current_position_quantity")
        return self


class StrategyEvaluationRequest(ContractModel):
    strategy_id: str
    symbol: str
    evaluated_at: datetime
    max_data_age_seconds: int = Field(ge=1, le=86400)


class StrategyEvaluationResponse(ContractModel):
    strategy_id: str
    symbol: str
    status: Literal["signal", "no_signal"]
    freshness: Literal["current", "stale", "incomplete"]
    data_as_of: datetime | None
    evaluated_at: datetime
    data_source: Literal["coinbase"]
    signal: StrategySignal | None = None
    # COR-02: stale and incomplete as for freshness; "no_setup" when a breakout is blocked by a gate;
    # "no_signal" when there is no breakout; None when an injected evaluator gives no outcome.
    outcome: Literal["signal", "no_signal", "no_setup", "stale", "incomplete"] | None = None


class RiskEvaluationRouteRequest(ContractModel):
    request: RiskEvaluationRequest
    policy: RiskPolicy
    context: RiskEvaluationContext
    evaluated_at: datetime


class RiskEvaluationResult(ContractModel):
    status: Literal["approved", "rejected", "needs_input"]
    approved_quantity: PositiveDecimal | None = None
    reasons: list[str]
    reason_codes: list[str] = Field(default_factory=list)


PaperId = Annotated[str, Field(min_length=1, pattern=r"^\S+$")]


class PaperOpeningBalance(ContractModel, frozen=True):
    asset: Annotated[str, Field(pattern=r"^[A-Z0-9]+$")]
    amount: PositiveDecimal
    decimal_places: Annotated[int, Field(strict=True, ge=0)]

    @field_validator("amount", mode="before")
    @classmethod
    def exact_input(cls, value):
        if not isinstance(value, (str, Decimal)):
            raise ValueError("provide opening amounts as decimal strings or Decimal")
        return value

    @model_validator(mode="after")
    def validate_precision(self):
        exponent = self.amount.as_tuple().exponent
        if not isinstance(exponent, int) or exponent < -self.decimal_places:
            raise ValueError("opening amount exceeds declared asset precision")
        return self


class OpenPaperBook(ContractModel, frozen=True):
    """An explicit empty collection opens an unfunded book; omission is invalid."""

    account_id: PaperId
    book_id: PaperId
    command_id: PaperId
    opening_balances: tuple[PaperOpeningBalance, ...]

    @model_validator(mode="after")
    def unique_assets(self):
        if len({row.asset for row in self.opening_balances}) != len(self.opening_balances):
            raise ValueError("duplicate opening asset")
        return self


class PaperBalance(ContractModel):
    """Balance amounts are denominated in `asset`."""

    asset: str
    available: NonNegativeFinite
    locked: NonNegativeFinite


class PaperPosition(ContractModel):
    """Quantity is base asset; prices and PnL are in quote-asset terms."""

    symbol: str
    base_quantity: PositiveFinite
    average_entry_price: PositiveFinite
    mark_price: PositiveFinite | None = None
    unrealized_pnl: float | None = Field(default=None, allow_inf_nan=False)


class PaperPortfolioSnapshot(ContractModel):
    """Paper-only snapshot; no live account or execution semantics."""

    mode: Literal["paper"]
    as_of: datetime
    cash_balances: list[PaperBalance]
    positions: list[PaperPosition]
    valuation_currency: str | None = None
    total_equity: NonNegativeFinite | None = None
