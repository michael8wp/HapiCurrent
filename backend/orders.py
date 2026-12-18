"""EX-01 paper order contracts. Exact integers and decimal text only; paper mode only.

An intent is a request; the single executor in `backend/order_engine.py` decides, reserves through
PB-03 holds and records every state change. Strategies and clients never post holds or trades for orders.
"""

from dataclasses import dataclass
from enum import Enum
from fractions import Fraction
import json
import math
import re

from backend.manual_funding import Initiator
from backend.time_us import Instant

_ID = re.compile(r'[^\s#]+')
_ASSET = re.compile(r'[A-Z0-9]{2,16}')
_PRICE = re.compile(r'(0|[1-9][0-9]*)(\.[0-9]+)?')


class OrderSide(Enum):
    BUY = 'buy'
    SELL = 'sell'


class OrderType(Enum):
    LIMIT = 'limit'
    MARKET = 'market'  # EX-04: accepted for submission and reservation; fills come from the EX-03 model.


class TimeInForce(Enum):
    GTC = 'gtc'
    GTD = 'gtd'
    IOC = 'ioc'  # EX-04: accepted for submission; the EX-03 model cancels any unmatched remainder.
    FOK = 'fok'  # EX-04: accepted for submission; the EX-03 model fills all or nothing.


class TradingMode(Enum):
    PAPER = 'paper'
    LIVE = 'live'  # Never accepted: LIVE-01 is not authorized.


class OrderState(Enum):
    OPEN = 'open'
    PARTIALLY_FILLED = 'partially_filled'
    FILLED = 'filled'
    CANCELLED = 'cancelled'
    EXPIRED = 'expired'
    REJECTED = 'rejected'


TERMINAL = frozenset({OrderState.FILLED, OrderState.CANCELLED, OrderState.EXPIRED, OrderState.REJECTED})


def valid_id(value) -> bool:
    return type(value) is str and _ID.fullmatch(value) is not None


def _units(value, zero=False) -> bool:
    return type(value) is int and (0 if zero else 1) <= value < 2**63


@dataclass(frozen=True, slots=True)
class OrderIntent:
    """One paper order request, limit or market (market orders carry no limit price).
    client_order_id is the idempotency key in the account.

    bot_id None is a manual parent order (initiator must be the manual user); a bot order must come
    from that bot (BOT or SCHEDULER). limit_price is decimal text, whole quote per whole base.
    """
    account_id: str
    book_id: str
    client_order_id: str
    bot_id: str | None
    initiator: Initiator
    base: str
    base_places: int
    quote: str
    quote_places: int
    side: OrderSide
    base_units: int
    order_type: OrderType
    limit_price: str | None
    time_in_force: TimeInForce
    expires_us: Instant | None
    mode: TradingMode
    expires_remainder_ns: int | None = None  # None: expiry precision unknown (never read as 0 ns)

    def __post_init__(self) -> None:
        if not all(valid_id(v) for v in (self.account_id, self.book_id, self.client_order_id)):
            raise ValueError('invalid order identifier')
        if self.bot_id is not None and not valid_id(self.bot_id):
            raise ValueError('invalid order identifier')
        if not isinstance(self.initiator, Initiator):
            raise ValueError('invalid initiator')
        if (type(self.base) is not str or type(self.quote) is not str or not _ASSET.fullmatch(self.base)
                or not _ASSET.fullmatch(self.quote) or self.base == self.quote):
            raise ValueError('invalid order product')
        for places in (self.base_places, self.quote_places):
            if type(places) is not int or not 0 <= places <= 18:
                raise ValueError('invalid order precision')
        for value, kind in ((self.side, OrderSide), (self.order_type, OrderType),
                            (self.time_in_force, TimeInForce), (self.mode, TradingMode)):
            if not isinstance(value, kind):
                raise ValueError('invalid order enum')
        if not _units(self.base_units):
            raise ValueError('invalid order units')
        if self.order_type is OrderType.MARKET and self.limit_price is not None:
            raise ValueError('market orders have no limit price')
        if self.limit_price is not None and (type(self.limit_price) is not str
                                             or not _PRICE.fullmatch(self.limit_price)
                                             or Fraction(self.limit_price) <= 0):
            raise ValueError('invalid limit price')
        if self.expires_us is not None and not isinstance(self.expires_us, Instant):
            raise ValueError('invalid expiry')
        if self.expires_remainder_ns is not None and (self.expires_us is None or type(self.expires_remainder_ns) is not int
                                                      or not 0 <= self.expires_remainder_ns < 1000):
            raise ValueError('invalid expiry')

    @property
    def product(self) -> str:
        return f'{self.base}-{self.quote}'

    @property
    def action(self) -> str:
        return f'{self.order_type.value}.{self.side.value}'

    def ratio(self) -> Fraction:
        """Limit as quote atomic units per base atomic unit (exact)."""
        return Fraction(self.limit_price) * 10**self.quote_places / 10**self.base_places

    def reserve(self, remaining: int) -> tuple[str, int, int]:
        """(asset, scale, units) to hold for the unfilled units: quote rounded up for buys, base for sells.

        The limit principal only; EX-04 admission adds the fee allowance or uses the market-buy cap.
        """
        if self.limit_price is None:
            raise ValueError('market orders reserve through EX-04 admission')
        if self.side is OrderSide.BUY:
            return self.quote, self.quote_places, math.ceil(remaining * self.ratio())
        return self.base, self.base_places, remaining

    def payload(self) -> str:
        return json.dumps([self.account_id, self.book_id, self.client_order_id, self.bot_id, self.initiator.value,
                           self.base, self.base_places, self.quote, self.quote_places, self.side.value,
                           str(self.base_units), self.order_type.value, self.limit_price, self.time_in_force.value,
                           None if self.expires_us is None else self.expires_us.unix_us, self.mode.value,
                           self.expires_remainder_ns])


def at_or_after(us: int, ns: int | None, bound_us: int, bound_ns: int | None) -> bool:
    """Is (us, ns) at or after (bound_us, bound_ns) under TIME-05?

    Different floor microseconds decide it. Within one microsecond the remainders decide it only when
    both are known. If either is unknown (None) no 0 ns is invented: the floor microseconds are
    compared, so the same microsecond counts as at-or-after.
    """
    if us != bound_us:
        return us > bound_us
    return True if ns is None or bound_ns is None else ns >= bound_ns


def provably_before(us: int, ns: int | None, bound_us: int, bound_ns: int | None) -> bool:
    """Is (us, ns) provably earlier than (bound_us, bound_ns)? Unknown precision never proves it."""
    if us != bound_us:
        return us < bound_us
    return ns is not None and bound_ns is not None and ns < bound_ns


def expired_at(intent: OrderIntent, us: int, ns: int | None) -> bool:
    """True when a GTD order's expiry is at or before (us, ns); GTC orders never expire."""
    return intent.expires_us is not None and at_or_after(
        us, ns, intent.expires_us.unix_us, intent.expires_remainder_ns)


def rejection(intent: OrderIntent, scales: dict, now) -> str | None:
    """Pure order checks before funds; None means the executor may try to reserve.

    now is the writer's wall sample (instant plus nanosecond remainder).
    """
    if intent.order_type is OrderType.MARKET:
        if intent.time_in_force not in (TimeInForce.IOC, TimeInForce.FOK):
            return 'unsupported_time_in_force'
    if (intent.time_in_force is TimeInForce.GTD) != (intent.expires_us is not None):
        return 'invalid_expiry'
    if expired_at(intent, now.instant.unix_us, now.remainder_ns):
        return 'invalid_expiry'
    if intent.limit_price is None and intent.order_type is not OrderType.MARKET:
        return 'limit_price_required'
    if scales.get(intent.base) != intent.base_places or scales.get(intent.quote) != intent.quote_places:
        return 'unsupported_product'
    return None


def fill_violation(intent: OrderIntent, base_units: int, quote_units: int) -> bool:
    """True when the fill price is worse than the limit (exact comparison). Market orders have
    no limit; their bound is the all-in quote cap checked by EX-04 admission.
    """
    if intent.order_type is OrderType.MARKET:
        return False
    bound = base_units * intent.ratio()
    return quote_units > bound if intent.side is OrderSide.BUY else quote_units < bound


@dataclass(frozen=True, slots=True)
class OrderFill:
    """One execution against an order, proposed by the executor's fill source (EX-03/04)."""
    execution_id: str
    base_units: int
    quote_units: int
    fee_units: int | None
    fee_asset: str | None
    executed_us: Instant
    executed_remainder_ns: int | None = None

    def __post_init__(self) -> None:
        if not valid_id(self.execution_id):
            raise ValueError('invalid execution identifier')
        if not _units(self.base_units) or not _units(self.quote_units):
            raise ValueError('invalid fill units')
        if self.fee_units is not None and not _units(self.fee_units, zero=True):
            raise ValueError('invalid fee units')
        if self.fee_asset is not None and (type(self.fee_asset) is not str or not _ASSET.fullmatch(self.fee_asset)):
            raise ValueError('invalid fee asset')
        if not isinstance(self.executed_us, Instant):
            raise ValueError('invalid execution instant')
        remainder = self.executed_remainder_ns
        if remainder is not None and (type(remainder) is not int or not 0 <= remainder < 1000):
            raise ValueError('invalid execution remainder')

    def binding(self, client: str) -> str:
        return json.dumps([client, self.execution_id, str(self.base_units), str(self.quote_units),
                           None if self.fee_units is None else str(self.fee_units), self.fee_asset,
                           self.executed_us.unix_us, self.executed_remainder_ns])


@dataclass(frozen=True, slots=True)
class OrderReceipt:
    """Order state after one recorded event."""
    account_id: str
    book_id: str
    client_order_id: str
    bot_id: str | None
    state: OrderState
    reason: str | None
    base_units: int
    filled_units: int
    remaining_units: int
    reserved_asset: str
    reserved_units: int
    hold_id: str | None
    revision: int
    updated_us: Instant
    updated_remainder_ns: int
    position_id: str | None = None


@dataclass(frozen=True, slots=True)
class OrderEvent:
    """One append-only order event: accepted, rejected, filled, cancelled or expired."""
    client_order_id: str
    revision: int
    kind: str
    command_id: str
    reason: str | None
    filled_units: int
    hold_id: str | None
    execution_id: str | None
    recorded_us: Instant
    recorded_remainder_ns: int
