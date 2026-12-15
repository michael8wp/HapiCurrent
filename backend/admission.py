"""EX-04 order admission contracts: typed risk decisions, decision references and admission records.

Pure data and checks only. The executor in `backend/order_engine.py` runs them inside its
BEGIN IMMEDIATE writer transaction. Paper only; nothing here sizes, reserves or places orders.
"""

from dataclasses import dataclass
from enum import Enum
from fractions import Fraction
import re

from backend.orders import valid_id

NOT_EVALUATED = 'not evaluated'
DEFAULT_EXPOSURE_PERCENT = '25'  # uncalibrated percent of total equity, used when no ceiling is configured
DEFAULT_TOTAL_EXPOSURE_PERCENT = '75'  #uncalibrated account-wide total (gross) exposure cap, percent of total equity
TOTAL_KEY = '*'  # exposure_ceilings.product value for the account-wide total cap (no product is named '*')


class RiskOutcome(Enum):
    APPROVE = 'approve'
    RESIZE = 'resize'
    REJECT = 'reject'
    NEEDS_INPUT = 'needs_input'


class TradingState(Enum):
    """BOT-01 owns the state machine; EX-04 only enforces the paused cancel-only rule."""
    NORMAL = 'normal'
    REDUCE_ONLY = 'reduce_only'
    PAUSED = 'paused'


def _units(value, zero=False):
    return type(value) is int and (0 if zero else 1) <= value < 2**63


def _optional_id(value):
    return value is None or valid_id(value)


@dataclass(frozen=True, slots=True)
class RiskDecision:
    """One decision from the risk-decision stage for one order.

    APPROVE keeps the requested base units. RESIZE carries the approved base units, which must be
    smaller than requested (sizing down is an explicit, recorded decision). REJECT and NEEDS_INPUT
    approve nothing. decision_id identifies the decision; policy_revision names the risk policy.
    """
    decision_id: str
    outcome: RiskOutcome
    approved_base_units: int | None = None
    policy_revision: str | None = None
    reason: str | None = None

    def __post_init__(self) -> None:
        if not valid_id(self.decision_id):
            raise ValueError('invalid risk decision identifier')
        if not isinstance(self.outcome, RiskOutcome):
            raise ValueError('invalid risk outcome')
        if not _optional_id(self.policy_revision):
            raise ValueError('invalid risk policy revision')
        if self.reason is not None and (type(self.reason) is not str or not self.reason.strip()):
            raise ValueError('invalid risk reason')
        if self.outcome is RiskOutcome.RESIZE:
            if not _units(self.approved_base_units):
                raise ValueError('resize needs approved base units')
        elif self.approved_base_units is not None:
            raise ValueError('only a resize carries approved base units')


@dataclass(frozen=True, slots=True)
class DecisionRefs:
    """References only: strategy signal, suite decision, risk decision and configuration revision."""
    strategy_signal_id: str | None = None
    suite_decision_id: str | None = None
    risk_decision_id: str | None = None
    configuration_revision: str | None = None

    def __post_init__(self) -> None:
        for value in (self.strategy_signal_id, self.suite_decision_id, self.risk_decision_id,
                      self.configuration_revision):
            if not _optional_id(value):
                raise ValueError('invalid decision reference')


_PERCENT = re.compile(r'[0-9]{1,3}(?:\.[0-9]{1,6})?')
_PRODUCT = re.compile(r'[A-Z0-9]+-[A-Z0-9]+')


def exposure_percent(value) -> Fraction:
    """A ceiling as percent of total equity: plain decimal text, above 0 and at most 100."""
    if type(value) is not str or not _PERCENT.fullmatch(value) or not 0 < Fraction(value) <= 100:
        raise ValueError('invalid exposure ceiling percent')
    return Fraction(value)


def check_product(product) -> None:
    if type(product) is not str or not _PRODUCT.fullmatch(product) \
            or product.split('-')[0] == product.split('-')[1]:
        raise ValueError('invalid product')


@dataclass(frozen=True, slots=True)
class ExposureCheck:
    """Per-product exposure check of one order against total equity (Kryso 2026-12-14).

    result: 'within', 'exceeded', or 'unknown' when a needed mark is missing, stale or in the future.
    Bot orders treat 'exceeded' and 'unknown' as hard rejections. Manual orders treat both as a warning
    that needs ceiling_ack. equity and post_fill_value are quote atomic units (Fractions) or None.
    """
    result: str
    limit_percent: str
    equity: Fraction | None
    post_fill_value: Fraction | None
    mark_problem: str | None = None


@dataclass(frozen=True, slots=True)
class ExposureCeilingChange:
    """One append-only ceiling change: account, product, old and new percent, source, TIME-05 time."""
    account_id: str
    product: str
    old_percent: str
    new_percent: str
    source: str
    recorded_us: object
    recorded_remainder_ns: int


@dataclass(frozen=True, slots=True)
class AdmissionRecord:
    """Durable admission record of one order (schema v12 `order_admissions`).

    manual_override marks a manual order admitted without a risk decision. would_have is what risk
    management would have decided ('approve', 'resize', 'reject', 'needs_input') or 'not evaluated'.
    """
    account_id: str
    book_id: str
    client_order_id: str
    requested_base_units: int
    approved_base_units: int | None
    risk_outcome: str | None
    risk_decision_id: str | None
    risk_policy_revision: str | None
    strategy_signal_id: str | None
    suite_decision_id: str | None
    configuration_revision: str | None
    manual_override: bool
    would_have: str | None
    ceiling_units: int | None
    reserved_asset: str | None
    reserved_units: int | None
    fee_allowance_units: int
    quote_cap_units: int | None
    fee_profile: tuple[str, str, int] | None  # (family, instrument, version)
    fee_rate_source: str | None
    trading_state: str | None
    legacy: bool = False  # True for orders recorded before schema v12: no admission record exists.
    ceiling_ack: bool = False  # manual acknowledgement of an exposure warning
    exposure_result: str | None = None  # within, exceeded, unknown, or None when not evaluated
    exposure_limit_percent: str | None = None
    total_exposure_result: str | None = None  # account-wide total: within, exceeded, unknown, or None
    total_exposure_limit_percent: str | None = None
    ceilings_exceeded: str | None = None  # 'product', 'total', 'product,total' when not within; else None
