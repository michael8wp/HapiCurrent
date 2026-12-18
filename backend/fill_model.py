"""EX-03 paper fill simulation: the pure fill-model contract and the Standard Conservative Queue model.

D4 locked 2026-12-13 (favor simulation fidelity where reasonable). A fill model is a pure function of a
FillContext (validated order state, immutable market evidence, venue rules, simulation clock, queue progress
and the shared consumed-liquidity ledger) and returns a FillProposal. It never touches a database, network,
credential or balance: SQLiteBooks/OrderEngine stays the only accounting writer and re-validates every
proposal (backend/fill_store.py). Exact integers and Fractions only; TIME-05 time pairs (floor microseconds
plus an optional 0-999 ns remainder, None = unknown, never read as 0 ns). Paper only; no live mode.
"""

import json
import math
import re
from dataclasses import dataclass, replace
from enum import Enum
from fractions import Fraction

from backend.exchange_evidence import CB, KR
from backend.market_evidence import (DepthSnapshot, RateQuality, TradePrint, VenueProfile, conformance, exact,
                                     fee_estimate)
from backend.orders import OrderIntent, OrderSide, OrderType, TimeInForce, at_or_after, provably_before, valid_id
from backend.time_us import Instant

_UNSIGNED = re.compile(r"0|[1-9][0-9]{0,63}")
_ASSET = re.compile(r"[A-Z0-9]{2,16}")
STANDARD_MODEL = "standard.conservative_queue"


class SimEnvironment(str, Enum):
    """Only PERFORMANCE proposals from an authoritative model may reach the operational ledgers."""
    PERFORMANCE = "performance"
    SHADOW = "shadow"          # comparative sensitivity runs (anchored 80%/60%); never written
    DIAGNOSTIC = "diagnostic"  # synthetic/reference/fault runs; never written


class Channel(str, Enum):
    WS = "ws"
    REST = "rest"


class Eligibility(str, Enum):
    ELIGIBLE = "eligible"  # evaluated against evidence; may or may not fill
    HELD = "held"          # evidence or venue state not good enough: nothing changes, the order stays open
    REJECTED = "rejected"  # the order breaks a venue rule: its remainder is cancelled with the reason


class Residual(str, Enum):
    NONE = "none"      # nothing left
    REST = "rest"      # remainder stays open (resting, or unchanged when held)
    CANCEL = "cancel"  # IOC/FOK/market remainder, or a venue-rule rejection
    EXPIRE = "expire"  # GTD expiry reached


def _int(value, label, *, minimum=0):
    if type(value) is not int:
        raise TypeError("integer required: " + label)
    if not minimum <= value < (1 << 63):
        raise ValueError("out of range: " + label)
    return value


def _ns(value):
    if value is not None and (type(value) is not int or not 0 <= value <= 999):
        raise TypeError("nanosecond remainder must be None or an int 0-999")


def _text(value, label):
    if type(value) is not str or not value or value.strip() != value or len(value) > 512:
        raise ValueError("invalid " + label)
    return value


def _encode(value):
    return json.dumps(value, allow_nan=False, sort_keys=True, separators=(",", ":"))


def _frac(value):
    return None if value is None else f"{value.numerator}/{value.denominator}"


def decimal_text(value: Fraction) -> str:
    """Exact decimal text when the Fraction terminates, otherwise 'n/d' (never a float)."""
    d = value.denominator
    twos = fives = 0
    while d % 2 == 0:
        d //= 2
        twos += 1
    while d % 5 == 0:
        d //= 5
        fives += 1
    if d != 1:
        return _frac(value)
    places = max(twos, fives)
    scaled = abs(value.numerator) * 10**places // value.denominator
    digits = str(scaled).rjust(places + 1, "0")
    text = digits if not places else digits[:-places] + "." + digits[-places:]
    if places:
        text = text.rstrip("0").rstrip(".")
    return ("-" if value < 0 else "") + text


def _canonical_price(price) -> str:
    value = exact(price, positive=True) if type(price) is str else price
    if type(value) not in (int, Fraction) or value <= 0:
        raise TypeError("exact positive price required")
    return _frac(Fraction(value))


def depth_key(family: str, instrument: str, book_side: str, price) -> str:
    """Consumed-liquidity key for one visible price level (Option A: venue, product, side, price)."""
    if book_side not in ("bid", "ask"):
        raise ValueError("book side must be bid or ask")
    return _encode(["depth", family, instrument, book_side, _canonical_price(price)])


def trade_key(family: str, instrument: str, trade_id: str) -> str:
    """Consumed-volume key for one public print, so no print is credited twice across operational orders."""
    return _encode(["trade", family, instrument, trade_id])


# ---- inputs ------------------------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class SimClock:
    now_us: Instant
    now_ns: int | None
    monotonic_ns: int | None = None

    def __post_init__(self):
        if not isinstance(self.now_us, Instant):
            raise TypeError("expected Instant")
        _ns(self.now_ns)
        if self.monotonic_ns is not None:
            _int(self.monotonic_ns, "monotonic ns")


@dataclass(frozen=True, slots=True)
class FreshnessPolicy:
    """Two-gate freshness (D4, tuned for ~73 ms Alaska -> US West Coast). Gate 1: local receipt age.
    Gate 2: exchange source time against receipt corrected by the calibrated server offset."""
    ws_receipt_us: int = 2_500_000
    rest_receipt_us: tuple = ((CB, 1_000_000), (KR, 3_000_000))
    ws_source_warn_us: int = 500_000
    ws_source_reject_us: int = 2_000_000
    rest_source_warn_us: int = 750_000
    rest_source_reject_us: int = 3_000_000
    latency: str = "observed"  # D4 options: observed | configured | recorded; only observed is implemented

    def __post_init__(self):
        for label in ("ws_receipt_us", "ws_source_warn_us", "ws_source_reject_us", "rest_source_warn_us",
                      "rest_source_reject_us"):
            _int(getattr(self, label), label)
        if type(self.rest_receipt_us) is not tuple or {f for f, _ in self.rest_receipt_us} != {CB, KR}:
            raise ValueError("REST receipt limits needed for every reviewed venue")
        for _, value in self.rest_receipt_us:
            _int(value, "rest receipt limit")
        if self.ws_source_warn_us > self.ws_source_reject_us or self.rest_source_warn_us > self.rest_source_reject_us:
            raise ValueError("warn threshold above reject threshold")
        if self.latency != "observed":
            raise ValueError("latency_mode_unsupported")

    def receipt_limit_us(self, channel, family):
        return self.ws_receipt_us if channel is Channel.WS else dict(self.rest_receipt_us)[family]

    def source_limits_us(self, channel):
        if channel is Channel.WS:
            return self.ws_source_warn_us, self.ws_source_reject_us
        return self.rest_source_warn_us, self.rest_source_reject_us

    def to_config(self):
        return dict(ws_receipt_us=self.ws_receipt_us, rest_receipt_us=dict(self.rest_receipt_us),
                    ws_source_warn_us=self.ws_source_warn_us, ws_source_reject_us=self.ws_source_reject_us,
                    rest_source_warn_us=self.rest_source_warn_us, rest_source_reject_us=self.rest_source_reject_us,
                    latency=self.latency)


@dataclass(frozen=True, slots=True)
class SimOrder:
    """Validated order state handed to a model. sequence is the authoritative order sequence (journal row)."""
    client_order_id: str
    sequence: int
    side: OrderSide
    order_type: OrderType
    time_in_force: TimeInForce
    base_units: int | None
    filled_units: int
    limit_price: str | None
    base: str
    quote: str
    base_places: int
    quote_places: int
    submitted_us: Instant
    submitted_ns: int | None
    expires_us: Instant | None = None
    expires_ns: int | None = None
    quote_budget_units: int | None = None  # quote-sized market buy (atomic quote units)

    def __post_init__(self):
        if not valid_id(self.client_order_id):
            raise ValueError("invalid order identifier")
        _int(self.sequence, "sequence", minimum=1)
        for value, kind in ((self.side, OrderSide), (self.order_type, OrderType), (self.time_in_force, TimeInForce)):
            if not isinstance(value, kind):
                raise TypeError("invalid order enum")
        for asset in (self.base, self.quote):
            if type(asset) is not str or not _ASSET.fullmatch(asset):
                raise ValueError("invalid asset")
        for places in (self.base_places, self.quote_places):
            if type(places) is not int or not 0 <= places <= 18:
                raise ValueError("invalid precision")
        if self.limit_price is not None:
            if type(self.limit_price) is not str:
                raise TypeError("limit price must be decimal text")
            exact(self.limit_price, positive=True)
        market = self.order_type is OrderType.MARKET
        if market != (self.limit_price is None):
            raise ValueError("limit orders need a limit price; market orders have none")
        if market and self.time_in_force not in (TimeInForce.IOC, TimeInForce.FOK):
            raise ValueError("market orders are IOC or FOK")
        if self.quote_budget_units is not None:
            _int(self.quote_budget_units, "quote budget", minimum=1)
            if not market or self.side is not OrderSide.BUY or self.base_units is not None or \
                    self.time_in_force is not TimeInForce.IOC or self.filled_units:
                raise ValueError("a quote budget is only for a fresh IOC market buy without base size")
        else:
            if self.base_units is None:
                raise ValueError("base size required")
            _int(self.base_units, "base units", minimum=1)
        _int(self.filled_units, "filled units")
        if self.base_units is not None and self.filled_units >= self.base_units:
            raise ValueError("order already filled")
        if not isinstance(self.submitted_us, Instant):
            raise TypeError("expected Instant")
        _ns(self.submitted_ns)
        if self.expires_us is not None and not isinstance(self.expires_us, Instant):
            raise TypeError("expected Instant")
        _ns(self.expires_ns)
        if (self.time_in_force is TimeInForce.GTD) != (self.expires_us is not None) or (
                self.expires_ns is not None and self.expires_us is None):
            raise ValueError("GTD orders, and only they, carry an expiry")

    @classmethod
    def from_intent(cls, intent: OrderIntent, *, sequence, filled_units, submitted_us, submitted_ns):
        return cls(intent.client_order_id, sequence, intent.side, intent.order_type, intent.time_in_force,
                   intent.base_units, filled_units, intent.limit_price, intent.base, intent.quote, intent.base_places,
                   intent.quote_places, submitted_us, submitted_ns, intent.expires_us, intent.expires_remainder_ns)

    @property
    def remaining(self) -> int | None:
        return None if self.base_units is None else self.base_units - self.filled_units

    def ratio(self, price=None) -> Fraction:
        """Quote atomic units per base atomic unit at price (default: the limit)."""
        value = exact(self.limit_price) if price is None else price
        return Fraction(value) * 10**self.quote_places / 10**self.base_places

    def to_wire(self):
        return dict(client=self.client_order_id, sequence=self.sequence, side=self.side.value,
                    type=self.order_type.value, tif=self.time_in_force.value, base_units=self.base_units,
                    filled_units=self.filled_units, limit=self.limit_price, base=self.base, quote=self.quote,
                    base_places=self.base_places, quote_places=self.quote_places,
                    submitted=[self.submitted_us.unix_us, self.submitted_ns],
                    expires=None if self.expires_us is None else [self.expires_us.unix_us, self.expires_ns],
                    quote_budget=self.quote_budget_units)


@dataclass(frozen=True, slots=True)
class MarketView:
    """Immutable evidence for one venue/product. Trades are prints already persisted (EX-02 store).
    gaps are trade-ID ranges known to be missing; gap_refilled says whether a REST refill covered them."""
    family: str
    instrument: str
    snapshot: DepthSnapshot | None
    snapshot_ref: str | None
    channel: Channel | None
    received_monotonic_ns: int | None
    trades: tuple
    trade_refs: tuple
    gaps: tuple
    gap_refilled: bool | None
    server_offset_us: int | None  # exchange clock minus local clock, from calibration; None = uncalibrated

    def __post_init__(self):
        if self.family not in (CB, KR):
            raise ValueError("unreviewed venue family")
        _text(self.instrument, "instrument")
        if self.snapshot is not None:
            if not isinstance(self.snapshot, DepthSnapshot):
                raise TypeError("expected DepthSnapshot")
            if (self.snapshot.family, self.snapshot.instrument) != (self.family, self.instrument):
                raise ValueError("snapshot is for another product")
            _text(self.snapshot_ref, "snapshot reference")
            if not isinstance(self.channel, Channel):
                raise TypeError("snapshot channel required")
        elif self.snapshot_ref is not None or self.channel is not None:
            raise ValueError("no snapshot, no snapshot reference")
        if self.received_monotonic_ns is not None:
            _int(self.received_monotonic_ns, "monotonic receipt")
        if type(self.trades) is not tuple or not all(isinstance(t, TradePrint) for t in self.trades):
            raise TypeError("trades must be a tuple of TradePrint")
        if len({t.trade_id for t in self.trades}) != len(self.trades):
            raise ValueError("duplicate trade")
        if all(_UNSIGNED.fullmatch(t.trade_id) for t in self.trades):
            object.__setattr__(self, "trades", tuple(sorted(self.trades, key=lambda t: int(t.trade_id))))
        if type(self.trade_refs) is not tuple or not all(type(r) is str and r for r in self.trade_refs):
            raise ValueError("invalid trade references")
        if type(self.gaps) is not tuple or not all(type(g) is tuple and len(g) == 2 and all(
                type(x) is str and _UNSIGNED.fullmatch(x) for x in g) for g in self.gaps):
            raise ValueError("invalid gaps")
        if (self.gap_refilled is None) != (not self.gaps) or (self.gaps and type(self.gap_refilled) is not bool):
            raise ValueError("gaps need an explicit refill result")
        if self.server_offset_us is not None and type(self.server_offset_us) is not int:
            raise TypeError("server offset must be integer microseconds")


@dataclass(frozen=True, slots=True)
class QueueState:
    """Resting progress at the exact limit price. ahead counts base atomic units of same-side volume."""
    price: str
    ahead_initial: int
    ahead_remaining: int
    fraction: str
    anchor_ref: str
    boundary_us: Instant
    boundary_ns: int | None
    band_us: int
    anchor_cursor: str | None
    cursor: str | None

    def __post_init__(self):
        exact(self.price, positive=True)
        _int(self.ahead_initial, "ahead")
        _int(self.ahead_remaining, "ahead")
        if self.ahead_remaining > self.ahead_initial:
            raise ValueError("queue cannot grow")
        _text(self.fraction, "fraction")
        _text(self.anchor_ref, "anchor reference")
        if not isinstance(self.boundary_us, Instant):
            raise TypeError("expected Instant")
        _ns(self.boundary_ns)
        _int(self.band_us, "band")
        for cursor in (self.anchor_cursor, self.cursor):
            if cursor is not None and not (type(cursor) is str and _UNSIGNED.fullmatch(cursor)):
                raise ValueError("invalid cursor")

    def to_wire(self):
        return dict(price=self.price, ahead_initial=self.ahead_initial, ahead_remaining=self.ahead_remaining,
                    fraction=self.fraction, anchor_ref=self.anchor_ref,
                    boundary=[self.boundary_us.unix_us, self.boundary_ns], band_us=self.band_us,
                    anchor_cursor=self.anchor_cursor, cursor=self.cursor)

    @classmethod
    def from_wire(cls, d):
        return cls(d["price"], d["ahead_initial"], d["ahead_remaining"], d["fraction"], d["anchor_ref"],
                   Instant(d["boundary"][0]), d["boundary"][1], d["band_us"], d["anchor_cursor"], d["cursor"])


@dataclass(frozen=True, slots=True)
class LiquidityUse:
    key: str
    displayed: int
    prior: tuple | None   # ledger entry (displayed, consumed) the model saw; the writer re-checks it
    amount: int
    consumed: int         # cumulative consumption at this displayed size after the use

    def to_wire(self):
        return dict(key=self.key, displayed=self.displayed, prior=None if self.prior is None else list(self.prior),
                    amount=self.amount, consumed=self.consumed)


@dataclass(frozen=True, slots=True)
class LiquidityLedger:
    """Shared consumed-liquidity ledger (Option A). It never mutates snapshots; a level resets only when
    its displayed size changes. Immutable: consume() returns a new ledger."""
    entries: tuple = ()

    def __post_init__(self):
        if type(self.entries) is not tuple:
            raise TypeError("entries must be a tuple")
        keys = [e[0] for e in self.entries]
        if keys != sorted(set(keys)):
            raise ValueError("ledger keys must be unique and sorted")
        for key, displayed, consumed in self.entries:
            _text(key, "ledger key")
            _int(displayed, "displayed", minimum=1)
            _int(consumed, "consumed")
            if consumed > displayed:
                raise ValueError("consumed beyond displayed")

    def entry(self, key):
        for k, displayed, consumed in self.entries:
            if k == key:
                return displayed, consumed
        return None

    def consumed_at(self, key, displayed) -> int:
        e = self.entry(key)
        return e[1] if e is not None and e[0] == displayed else 0

    def available(self, key, displayed) -> int:
        return displayed - self.consumed_at(key, displayed)

    def consume(self, key, displayed, amount):
        before = self.consumed_at(key, displayed)
        if not 0 < amount <= displayed - before:
            raise ValueError("cannot consume beyond available liquidity")
        use = LiquidityUse(key, displayed, self.entry(key), amount, before + amount)
        rest = tuple(e for e in self.entries if e[0] != key)
        return LiquidityLedger(tuple(sorted(rest + ((key, displayed, before + amount),)))), use


@dataclass(frozen=True, slots=True)
class FillContext:
    order: SimOrder
    market: MarketView
    profile: VenueProfile | None
    clock: SimClock
    queue: QueueState | None
    ledger: LiquidityLedger
    environment: SimEnvironment
    implementation_revision: str
    strategy: tuple | None = None  # (strategy id, config version); optional for manual orders
    risk: tuple | None = None      # (risk decision reference, result)

    def __post_init__(self):
        for value, kind in ((self.order, SimOrder), (self.market, MarketView), (self.clock, SimClock),
                            (self.ledger, LiquidityLedger), (self.environment, SimEnvironment)):
            if not isinstance(value, kind):
                raise TypeError("invalid fill context")
        if self.queue is not None and not isinstance(self.queue, QueueState):
            raise TypeError("invalid queue state")
        if self.profile is not None:
            if not isinstance(self.profile, VenueProfile):
                raise TypeError("expected VenueProfile")
            if (self.profile.family, self.profile.instrument) != (self.market.family, self.market.instrument):
                raise ValueError("profile is for another product")
            if (self.profile.base, self.profile.quote) != (self.order.base, self.order.quote):
                raise ValueError("profile assets differ from the order")
        _text(self.implementation_revision, "implementation revision")
        for pair in (self.strategy, self.risk):
            if pair is not None and not (type(pair) is tuple and len(pair) == 2 and all(
                    type(v) is str and v for v in pair)):
                raise ValueError("strategy and risk references are (id, version/result) text pairs")


# ---- outputs -----------------------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class FillPart:
    source: str      # 'depth' level or public 'trade'
    ref: str         # depth price (decimal text) or trade ID
    price: str
    base_units: int
    quote_exact: Fraction

    def to_wire(self):
        return dict(source=self.source, ref=self.ref, price=self.price, base_units=self.base_units,
                    quote_exact=_frac(self.quote_exact))


@dataclass(frozen=True, slots=True)
class ProposedFill:
    liquidity: str
    base_units: int
    quote_exact: Fraction        # quote atomic units, exact
    quote_units: int             # rounded against the order: buys up, sells down, never past the limit
    fee_exact: Fraction | None   # fee asset atomic units, exact
    fee_units: int | None        # rounded up; None = unknown (never silently 0)
    fee_asset: str | None
    fee_quality: str
    fee_source: str
    fee_reason: str | None
    executed_us: Instant
    executed_ns: int | None
    parts: tuple
    average_price: Fraction      # whole quote per whole base

    def to_wire(self):
        return dict(liquidity=self.liquidity, base_units=self.base_units, quote_exact=_frac(self.quote_exact),
                    quote_units=self.quote_units, fee_exact=_frac(self.fee_exact), fee_units=self.fee_units,
                    fee_asset=self.fee_asset, fee_quality=self.fee_quality, fee_source=self.fee_source,
                    fee_reason=self.fee_reason, executed=[self.executed_us.unix_us, self.executed_ns],
                    parts=[p.to_wire() for p in self.parts], average_price=decimal_text(self.average_price))


@dataclass(frozen=True, slots=True)
class ModelInfo:
    model_id: str
    version: str
    config: str          # canonical JSON
    authoritative: bool
    stochastic: bool
    seed: int | None

    def to_wire(self):
        return dict(model_id=self.model_id, version=self.version, config=json.loads(self.config),
                    authoritative=self.authoritative, stochastic=self.stochastic, seed=self.seed)


@dataclass(frozen=True, slots=True)
class Provenance:
    model: ModelInfo
    environment: SimEnvironment
    strategy: tuple | None
    risk: tuple | None
    implementation_revision: str
    requested_units: int | None
    available_units: int
    average_price: str | None
    freshness: tuple
    flags: tuple
    uncertainty: tuple
    evidence: tuple

    @property
    def confidence(self) -> str:
        return "observed" if not self.uncertainty else "reduced"

    def to_wire(self):
        return dict(model=self.model.to_wire(), environment=self.environment.value,
                    strategy=None if self.strategy is None else list(self.strategy),
                    risk=None if self.risk is None else list(self.risk),
                    implementation_revision=self.implementation_revision, requested_units=self.requested_units,
                    available_units=self.available_units, average_price=self.average_price,
                    freshness=dict(self.freshness), flags=list(self.flags), uncertainty=list(self.uncertainty),
                    confidence=self.confidence, evidence=[list(e) for e in self.evidence])


@dataclass(frozen=True, slots=True)
class FillProposal:
    order: SimOrder
    eligibility: Eligibility
    reasons: tuple
    fill: ProposedFill | None
    residual: Residual
    residual_units: int
    queue_before: QueueState | None
    queue_after: QueueState | None
    uses: tuple
    ledger: LiquidityLedger
    provenance: Provenance

    def to_wire(self):
        return dict(order=self.order.to_wire(), eligibility=self.eligibility.value, reasons=list(self.reasons),
                    fill=None if self.fill is None else self.fill.to_wire(), residual=self.residual.value,
                    residual_units=self.residual_units,
                    queue_before=None if self.queue_before is None else self.queue_before.to_wire(),
                    queue_after=None if self.queue_after is None else self.queue_after.to_wire(),
                    uses=[u.to_wire() for u in self.uses], provenance=self.provenance.to_wire())


# ---- the contract ------------------------------------------------------------------------------------
class FillModel:
    """Pluggable pure fill model. Subclasses set model_id/version, report config() and implement evaluate().
    Stochastic models must be given a reproducible seed. Only authoritative models may feed the ledgers."""
    model_id = "abstract"
    version = "0"
    authoritative = False
    stochastic = False

    def __init__(self, *, seed=None):
        if seed is not None and type(seed) is not int:
            raise TypeError("seed must be an integer")
        if self.stochastic and seed is None:
            raise ValueError("seed_required")
        self.seed = seed

    def config(self) -> dict:
        return {}

    def info(self) -> ModelInfo:
        return ModelInfo(self.model_id, self.version, _encode(self.config()), self.authoritative, self.stochastic,
                         self.seed)

    def evaluate(self, context: FillContext) -> FillProposal:
        raise NotImplementedError


class _Draft:
    """Mutable working state inside one evaluation; frozen into a FillProposal at the end."""

    def __init__(self, model, ctx):
        self.model, self.ctx = model, ctx
        self.flags, self.uncertainty, self.evidence = set(), set(), []
        self.freshness = {}
        self.ledger, self.uses = ctx.ledger, []
        self.available = 0

    def proposal(self, eligibility, reasons, residual, *, fill=None, queue_after="same"):
        o = self.ctx.order
        queue_after = self.ctx.queue if queue_after == "same" else queue_after
        if eligibility is not Eligibility.ELIGIBLE:
            self.ledger, self.uses, fill, queue_after = self.ctx.ledger, [], None, self.ctx.queue
        if o.base_units is None:
            residual_units = 0
        else:
            residual_units = o.remaining - (fill.base_units if fill else 0)
        provenance = Provenance(
            self.model.info(), self.ctx.environment, self.ctx.strategy, self.ctx.risk,
            self.ctx.implementation_revision, o.remaining, self.available,
            None if fill is None else decimal_text(fill.average_price), tuple(sorted(self.freshness.items())),
            tuple(sorted(self.flags)), tuple(sorted(self.uncertainty)), tuple(self.evidence))
        return FillProposal(o, eligibility, tuple(reasons), fill, residual, residual_units, self.ctx.queue,
                            queue_after, tuple(self.uses), self.ledger, provenance)


def _rounded_quote(order, base_units, quote_exact):
    """Round against the paper trader (buys up, sells down) without ever crossing the limit."""
    if order.side is OrderSide.BUY:
        units = math.ceil(quote_exact)
        if order.limit_price is not None:
            units = min(units, math.floor(base_units * order.ratio()))
    else:
        units = math.floor(quote_exact)
        if order.limit_price is not None:
            units = max(units, math.ceil(base_units * order.ratio()))
    return units


def _fill(draft, liquidity, parts, executed_us, executed_ns):
    ctx, o = draft.ctx, draft.ctx.order
    base_units = sum(p.base_units for p in parts)
    quote_exact = sum((p.quote_exact for p in parts), Fraction(0))
    quote_units = _rounded_quote(o, base_units, quote_exact)
    if quote_units < 1:
        quote_units = 1 if o.side is OrderSide.BUY else 0
    profile = ctx.profile
    estimate = fee_estimate(profile, quote_exact / 10**o.quote_places, liquidity,
                            base_quantity=Fraction(base_units, 10**o.base_places))
    reason, fee_exact, fee_units, fee_asset = estimate.reason, None, None, None
    if reason is None:
        if estimate.currency is None:
            reason = "fee_currency_unknown"
        elif estimate.currency not in (o.base, o.quote):
            reason = "fee_currency_unsupported"
        else:
            places = o.quote_places if estimate.currency == o.quote else o.base_places
            fee_exact = estimate.amount * 10**places
            fee_units, fee_asset = math.ceil(fee_exact), estimate.currency
    if reason is not None:
        draft.flags.add("fee_" + reason)
    average = (quote_exact / 10**o.quote_places) / (Fraction(base_units) / 10**o.base_places)
    return ProposedFill(liquidity, base_units, quote_exact, quote_units, fee_exact, fee_units, fee_asset,
                        profile.rate_quality.value, profile.rate_source.value, reason, executed_us, executed_ns,
                        tuple(parts), average)


def _not_after(t_us, t_ns, b_us, b_ns):
    """Provably at or before the bound under TIME-05."""
    return t_us < b_us or (t_us == b_us and t_ns is not None and b_ns is not None and t_ns <= b_ns)


def _position(t_us, t_ns, b_us, b_ns, band):
    if provably_before(b_us + band, b_ns, t_us, t_ns):
        return "after"
    if _not_after(t_us, t_ns, b_us - band, b_ns):
        return "before"
    return "uncertain"


def _expired(order, us, ns):
    return order.expires_us is not None and at_or_after(us, ns, order.expires_us.unix_us, order.expires_ns)


def _atomic(order, size_text):
    return math.floor(exact(size_text) * 10**order.base_places)


class ConservativeQueueModel(FillModel):
    """Standard - Conservative Queue (D4 default). Marketable quantity walks visible depth through the shared
    consumed-liquidity ledger; a resting remainder starts behind 100% of the visible same-side quantity at its
    exact limit price and advances only on qualifying observed executions (cancellations give no credit)."""
    model_id = STANDARD_MODEL
    version = "2"
    authoritative = True
    queue_fraction = Fraction(1)

    def __init__(self, *, aggressor=None, trade_through="fill", uncertainty_us=0, freshness=None, seed=None):
        super().__init__(seed=seed)
        pairs = tuple(sorted(aggressor or ()))
        if not all(type(p) is tuple and len(p) == 2 and type(p[0]) is str and p[1] in ("buy", "sell") for p in pairs):
            raise ValueError("aggressor map is (native side, 'buy'|'sell') pairs")
        if trade_through not in ("fill", "clear_queue"):
            raise ValueError("trade_through must be 'fill' or 'clear_queue'")
        _int(uncertainty_us, "uncertainty band")
        freshness = FreshnessPolicy() if freshness is None else freshness
        if not isinstance(freshness, FreshnessPolicy):
            raise TypeError("expected FreshnessPolicy")
        self.aggressor, self.trade_through = pairs, trade_through
        self.uncertainty_us, self.freshness = uncertainty_us, freshness

    def config(self):
        return dict(queue_ahead=str(self.queue_fraction), trade_through=self.trade_through,
                    uncertainty_us=self.uncertainty_us, aggressor=dict(self.aggressor),
                    freshness=self.freshness.to_config())

    # -- evaluation --
    def evaluate(self, context: FillContext) -> FillProposal:
        if not isinstance(context, FillContext):
            raise TypeError("expected FillContext")
        draft = _Draft(self, context)
        o, clock = context.order, context.clock
        if context.profile is None:
            return draft.proposal(Eligibility.HELD, ("no_venue_profile",), Residual.REST)
        if context.profile.status != "online":
            return draft.proposal(Eligibility.HELD, ("venue_not_online",), Residual.REST)
        if context.queue is None:
            return self._first(draft)
        return self._resting(draft, context.queue)

    def _gates(self, draft):
        ctx = draft.ctx
        view, snap, clock = ctx.market, ctx.market.snapshot, ctx.clock
        limit_us = self.freshness.receipt_limit_us(view.channel, view.family)
        if view.received_monotonic_ns is not None and clock.monotonic_ns is not None:
            age_ns, basis = clock.monotonic_ns - view.received_monotonic_ns, "monotonic"
        else:
            basis = "wall"
            if provably_before(clock.now_us.unix_us, clock.now_ns, snap.received_us.unix_us, snap.received_remainder_ns):
                age_ns = -1
            else:
                age_ns = (clock.now_us.unix_us - snap.received_us.unix_us) * 1000 + \
                    (999 if clock.now_ns is None else clock.now_ns) - (snap.received_remainder_ns or 0)
                if clock.now_ns is None or snap.received_remainder_ns is None:
                    draft.uncertainty.add("receipt_age_upper_bound")
        draft.freshness.update(channel=view.channel.value, receipt_age_ns=age_ns, receipt_basis=basis,
                               receipt_limit_us=limit_us, source_age_us=None)
        if age_ns < 0:
            return "future_evidence"
        if age_ns > limit_us * 1000:
            return "stale_evidence"
        if snap.source_us is None:
            draft.uncertainty.add("source_time_unavailable")
            return None
        offset = view.server_offset_us
        if offset is None:
            draft.uncertainty.add("clock_uncalibrated")
            offset = 0
        source_age = snap.received_us.unix_us + offset - snap.source_us.unix_us
        draft.freshness["source_age_us"] = source_age
        warn, reject = self.freshness.source_limits_us(view.channel)
        if source_age > reject:
            return "source_stale"
        if -source_age > reject:
            return "source_future"
        if abs(source_age) > warn:
            draft.flags.add("source_age_warn")
        return None

    def _rule(self, draft):
        o, profile = draft.ctx.order, draft.ctx.profile
        if o.order_type is OrderType.LIMIT:
            if profile.minimum_quote is not None or profile.minimum_cost is not None:
                draft.flags.update(("notional_check_exchange_documented", "notional_check_advanced_unverified"))
            return conformance(profile, Fraction(o.base_units, 10**o.base_places), exact(o.limit_price))
        if o.quote_budget_units is not None:
            budget = Fraction(o.quote_budget_units, 10**o.quote_places)
            if profile.quote_step is not None and budget % exact(profile.quote_step):
                return "quote_increment"
            if profile.minimum_quote is not None and budget < exact(profile.minimum_quote):
                return "below_minimum_quote"
            return None
        size = Fraction(o.base_units, 10**o.base_places)
        if profile.base_step is None:
            return "unknown_base_increment"
        if size % exact(profile.base_step):
            return "base_increment"
        if profile.minimum_base is not None and size < exact(profile.minimum_base):
            return "below_minimum_base"
        return None

    def _first(self, draft):
        ctx = draft.ctx
        o, view, snap, clock = ctx.order, ctx.market, ctx.market.snapshot, ctx.clock
        if snap is None:
            return draft.proposal(Eligibility.HELD, ("no_depth",), Residual.REST)
        draft.evidence.append(("depth", view.snapshot_ref))
        held = self._gates(draft)
        if held:
            return draft.proposal(Eligibility.HELD, (held,), Residual.REST)
        if _expired(o, clock.now_us.unix_us, clock.now_ns):
            return draft.proposal(Eligibility.ELIGIBLE, ("expired",), Residual.EXPIRE)
        if o.filled_units == 0:
            broken = self._rule(draft)
            if broken:
                return draft.proposal(Eligibility.REJECTED, (broken,), Residual.CANCEL)
        parts, stopped_by_budget = self._walk(draft)
        fill = _fill(draft, "taker", parts, clock.now_us, clock.now_ns) if parts else None
        filled = 0 if fill is None else fill.base_units
        if o.base_units is None:  # quote-sized market buy
            if fill is None:
                return draft.proposal(Eligibility.ELIGIBLE, ("no_marketable_liquidity",), Residual.CANCEL)
            if stopped_by_budget:
                return draft.proposal(Eligibility.ELIGIBLE, (), Residual.NONE, fill=fill, queue_after=None)
            return draft.proposal(Eligibility.ELIGIBLE, ("market_residual",), Residual.CANCEL, fill=fill,
                                  queue_after=None)
        if filled == o.remaining:
            return draft.proposal(Eligibility.ELIGIBLE, (), Residual.NONE, fill=fill, queue_after=None)
        if o.order_type is OrderType.MARKET or o.time_in_force in (TimeInForce.IOC, TimeInForce.FOK):
            if fill is None and o.time_in_force is TimeInForce.FOK and draft.available:
                reason = "fok_unfilled"
            elif fill is None:
                reason = "no_marketable_liquidity" if o.time_in_force is not TimeInForce.FOK else "fok_unfilled"
            else:
                reason = "market_residual" if o.order_type is OrderType.MARKET else "ioc_residual"
            if snap.truncated and fill is not None:
                draft.flags.add("depth_truncated")
            return draft.proposal(Eligibility.ELIGIBLE, (reason,), Residual.CANCEL, fill=fill, queue_after=None)
        return draft.proposal(Eligibility.ELIGIBLE, (), Residual.REST, fill=fill, queue_after=self._anchor(draft))

    def _crossing(self, order, price):
        if order.limit_price is None:
            return True
        limit = exact(order.limit_price)
        return price <= limit if order.side is OrderSide.BUY else price >= limit

    def _walk(self, draft):
        ctx = draft.ctx
        o, snap = ctx.order, ctx.market.snapshot
        buy = o.side is OrderSide.BUY
        levels, book_side = (snap.asks, "ask") if buy else (snap.bids, "bid")
        candidates = []
        for level in levels:
            price = exact(level.price)
            if not self._crossing(o, price):
                break
            displayed = _atomic(o, level.size)
            if displayed == 0:
                draft.uncertainty.add("sub_atomic_level")
                continue
            key = depth_key(snap.family, snap.instrument, book_side, price)
            available = draft.ledger.available(key, displayed)
            if available == 0:
                draft.flags.add("consumed_liquidity")
                continue
            candidates.append((price, level.price, key, displayed, available))
        draft.available = sum(c[4] for c in candidates)
        if o.time_in_force is TimeInForce.FOK and draft.available < o.remaining:
            return [], False
        need, budget = o.remaining, o.quote_budget_units
        left = None if budget is None else Fraction(budget)
        parts, stopped = [], False
        for price, text, key, displayed, available in candidates:
            ratio = o.ratio(price)
            take = available if need is None else min(available, need)
            if left is not None:
                affordable = math.floor(left / ratio)
                if affordable < take:
                    take, stopped = affordable, True
            if take > 0:
                draft.ledger, use = draft.ledger.consume(key, displayed, take)
                draft.uses.append(use)
                parts.append(FillPart("depth", decimal_text(price), text, take, take * ratio))
                if need is not None:
                    need -= take
                if left is not None:
                    left -= take * ratio
            if stopped or need == 0:
                break
        return parts, stopped

    def _anchor(self, draft):
        ctx = draft.ctx
        o, view, snap = ctx.order, ctx.market, ctx.market.snapshot
        limit = exact(o.limit_price)
        same = snap.bids if o.side is OrderSide.BUY else snap.asks
        visible = next((_atomic(o, lv.size) for lv in same if exact(lv.price) == limit), 0)
        ahead = math.ceil(visible * self.queue_fraction)
        band = self.uncertainty_us
        offset = view.server_offset_us or 0
        if snap.source_us is not None:
            anchor = (snap.source_us.unix_us, snap.source_remainder_ns)
        else:
            anchor = (snap.received_us.unix_us + offset, snap.received_remainder_ns)
            band = max(band, self.freshness.source_limits_us(view.channel)[0])
            draft.flags.add("anchor_receipt_time")
        submitted = (o.submitted_us.unix_us + offset, o.submitted_ns)
        boundary = submitted if provably_before(anchor[0], anchor[1], submitted[0], submitted[1]) else anchor
        cursor = snap.trade_cursor if snap.trade_cursor and _UNSIGNED.fullmatch(snap.trade_cursor) else None
        return QueueState(o.limit_price, ahead, ahead, str(self.queue_fraction), view.snapshot_ref,
                          Instant(boundary[0]), boundary[1], band, cursor, None)

    def _resting(self, draft, queue):
        ctx = draft.ctx
        o, view, clock = ctx.order, ctx.market, ctx.clock
        if o.order_type is not OrderType.LIMIT or o.time_in_force not in (TimeInForce.GTC, TimeInForce.GTD):
            raise ValueError("only GTC/GTD limit orders rest")
        trades = view.trades
        if trades and not all(_UNSIGNED.fullmatch(t.trade_id) for t in trades):
            return draft.proposal(Eligibility.HELD, ("non_numeric_trade_ids",), Residual.REST)
        if view.gaps:
            if not view.gap_refilled:
                return draft.proposal(Eligibility.HELD, ("evidence_gap_unrefilled",), Residual.REST)
            draft.flags.add("evidence_gap")
        draft.evidence.extend(("trades", ref) for ref in view.trade_refs)
        limit = exact(o.limit_price)
        buy = o.side is OrderSide.BUY
        aggressors = dict(self.aggressor)
        ahead, cursor, remaining = queue.ahead_remaining, queue.cursor, o.remaining
        parts, last = [], None
        for t in trades:
            tid = int(t.trade_id)
            if cursor is not None and tid <= int(cursor):
                continue
            if queue.anchor_cursor is not None:
                position = "after" if tid > int(queue.anchor_cursor) else "before"
            elif t.time_us is None:
                draft.uncertainty.add("trade_time_unknown")
                position = "skip"
            else:
                position = _position(t.time_us.unix_us, t.time_remainder_ns, queue.boundary_us.unix_us,
                                     queue.boundary_ns, queue.band_us)
                if position == "uncertain":
                    draft.uncertainty.add("uncertainty_band")
            if position != "after":
                cursor = t.trade_id
                continue
            if t.time_us is not None and _expired(o, t.time_us.unix_us, t.time_remainder_ns):
                break
            price, size = exact(t.price), _atomic(o, t.size)
            key = trade_key(view.family, view.instrument, t.trade_id)
            prior = draft.ledger.consumed_at(key, size) if size else 0
            if (price < limit) if buy else (price > limit):
                draft.flags.add("trade_through")
                ahead = 0
                eligible = size - prior if self.trade_through == "fill" else 0
            elif price == limit:
                side = aggressors.get(t.native_side)
                if side is None:
                    draft.uncertainty.add("unknown_aggressor")
                    cursor = t.trade_id
                    continue
                if side == o.side.value:  # same side as us: it lifted the other side of the book
                    cursor = t.trade_id
                    continue
                used = min(ahead, size)
                ahead -= used
                eligible = max(0, size - used - prior)
            else:
                cursor = t.trade_id
                continue
            take = min(eligible, remaining)
            draft.available += max(eligible, 0)
            if take > 0:
                draft.ledger, use = draft.ledger.consume(key, size, take)
                draft.uses.append(use)
                parts.append(FillPart("trade", t.trade_id, o.limit_price, take, take * o.ratio()))
                draft.evidence.append(("trade", t.trade_id))
                remaining -= take
                last = t
            cursor = t.trade_id
            if remaining == 0:
                break
        after = replace(queue, ahead_remaining=ahead, cursor=cursor)
        fill = _fill(draft, "maker", parts, last.time_us, last.time_remainder_ns) if parts else None
        if fill is not None and fill.base_units == o.remaining:
            return draft.proposal(Eligibility.ELIGIBLE, (), Residual.NONE, fill=fill, queue_after=None)
        if _expired(o, clock.now_us.unix_us, clock.now_ns):
            return draft.proposal(Eligibility.ELIGIBLE, ("expired",), Residual.EXPIRE, fill=fill, queue_after=None)
        return draft.proposal(Eligibility.ELIGIBLE, (), Residual.REST, fill=fill, queue_after=after)


class ComparativeAnchoredQueue(ConservativeQueueModel):
    """Shadow comparison (anchored 80%/60%, uncalibrated sensitivity assumptions). Never authoritative:
    its proposals carry their own ledger copy and the writer refuses them."""
    model_id = "comparative.anchored_queue"
    authoritative = False

    def __init__(self, fraction, **kw):
        if type(fraction) is not Fraction or not 0 < fraction < 1:
            raise ValueError("comparative queue fraction must be a Fraction strictly between 0 and 1")
        super().__init__(**kw)
        self.queue_fraction = fraction


class PriceCrossingReference(FillModel):
    """Reference/diagnostic: fills the whole remainder at the limit the moment the opposite best price
    crosses it. For comparison and diagnostics only; never authoritative."""
    model_id = "reference.price_crossing"
    version = "2"

    def evaluate(self, context: FillContext) -> FillProposal:
        draft = _Draft(self, context)
        o, snap, clock = context.order, context.market.snapshot, context.clock
        if snap is None or context.profile is None or o.base_units is None:
            return draft.proposal(Eligibility.HELD, ("no_depth",), Residual.REST)
        draft.evidence.append(("depth", context.market.snapshot_ref))
        levels = snap.asks if o.side is OrderSide.BUY else snap.bids
        best = exact(levels[0].price) if levels else None
        crosses = best is not None and (o.limit_price is None or (
            best <= exact(o.limit_price) if o.side is OrderSide.BUY else best >= exact(o.limit_price)))
        if not crosses:
            residual = Residual.REST if o.time_in_force in (TimeInForce.GTC, TimeInForce.GTD) else Residual.CANCEL
            return draft.proposal(Eligibility.ELIGIBLE, (), residual, queue_after=None)
        price = best if o.limit_price is None else exact(o.limit_price)
        draft.available = o.remaining
        part = FillPart("depth", decimal_text(price), decimal_text(price), o.remaining, o.remaining * o.ratio(price))
        fill = _fill(draft, "taker", [part], clock.now_us, clock.now_ns)
        return draft.proposal(Eligibility.ELIGIBLE, (), Residual.NONE, fill=fill, queue_after=None)


def evaluate_batch(model: FillModel, contexts) -> tuple:
    """Evaluate orders that share evidence in authoritative sequence order, threading the shared
    consumed-liquidity ledger so the earliest order consumes first (Option A)."""
    ordered = sorted(contexts, key=lambda c: c.order.sequence)
    if len({c.order.sequence for c in ordered}) != len(ordered):
        raise ValueError("duplicate authoritative sequence")
    if len({c.environment for c in ordered}) > 1:
        raise ValueError("one environment per batch")
    results, ledger = [], None
    for ctx in ordered:
        proposal = model.evaluate(ctx if ledger is None else replace(ctx, ledger=ledger))
        ledger = proposal.ledger
        results.append(proposal)
    return tuple(results)


def _floats(value):
    """True when anything other than JSON-exact scalars (int, str, bool, None) hides in a wire value."""
    if isinstance(value, dict):
        return any(_floats(v) for v in value.values())
    if isinstance(value, (list, tuple)):
        return any(_floats(v) for v in value)
    return not (value is None or type(value) in (int, str, bool))


def proposal_violation(proposal: FillProposal, order: SimOrder, queue: QueueState | None,
                       ledger: LiquidityLedger) -> str | None:
    """Contract check every proposal must pass against the state it claims to start from."""
    if not isinstance(proposal, FillProposal):
        return "invalid_proposal"
    if proposal.order != order:
        return "stale_order_state"
    if proposal.queue_before != queue:
        return "stale_queue_state"
    for use in proposal.uses:
        if not isinstance(use, LiquidityUse) or ledger.entry(use.key) != use.prior:
            return "stale_liquidity"
    if not isinstance(proposal.eligibility, Eligibility) or not isinstance(proposal.residual, Residual):
        return "invalid_proposal"
    info = proposal.provenance.model
    if info.stochastic and info.seed is None:
        return "seed_required"
    fill = proposal.fill
    if proposal.eligibility is not Eligibility.ELIGIBLE and (fill is not None or proposal.uses or
                                                             proposal.queue_after != queue):
        return "held_with_effects"
    filled = 0 if fill is None else fill.base_units
    if fill is not None:
        if type(fill.base_units) is not int or type(fill.quote_units) is not int or fill.base_units < 1:
            return "invalid_fill"
        if order.base_units is not None and fill.base_units > order.remaining:
            return "overfill"
        if order.quote_budget_units is not None and fill.quote_units > order.quote_budget_units:
            return "overfill"
        if order.limit_price is not None:
            bound = fill.base_units * order.ratio()
            if fill.quote_units > bound if order.side is OrderSide.BUY else fill.quote_units < bound:
                return "limit_violated"
        if fill.fee_units is not None and (type(fill.fee_units) is not int or fill.fee_units < 0):
            return "invalid_fee"
    expected = 0 if order.base_units is None else order.remaining - filled
    if proposal.residual_units != expected or (order.base_units is not None and
                                               (proposal.residual is Residual.NONE) != (expected == 0)):
        return "residual_mismatch"
    if _floats(proposal.to_wire()):
        return "float_value"
    return None