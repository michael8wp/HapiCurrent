"""EX-02 paper market evidence and venue profiles. No network client, no orders, no live mode.

Exact decimal text and Fractions only (never floats). Times are TIME-05 pairs: signed i64 floor
microseconds plus an optional 0-999 ns remainder; None means the source never had that precision.
D4 choices (freshness threshold, time basis, fee source and tier, snapshot/cursor alignment) are
explicit caller inputs here, never silent defaults.
"""

import re
from dataclasses import dataclass
from enum import Enum
from fractions import Fraction
from math import ceil

from backend.exchange_evidence import CB, KR, _MARKETS, Evidence
from backend.orders import OrderSide, provably_before
from backend.source_time import SourceTime
from backend.time_us import Instant

FAMILIES = (CB, KR)
_DECIMAL = re.compile(r"-?(?:0|[1-9][0-9]{0,127})(?:\.[0-9]{1,128})?")
_UNSIGNED = re.compile(r"0|[1-9][0-9]{0,63}")


def exact(token, *, positive=False, nonnegative=False) -> Fraction:
    """Exact value of plain decimal text; exponents, floats and blanks are refused."""
    if type(token) is not str:
        raise TypeError("exact decimal text required")
    if not _DECIMAL.fullmatch(token):
        raise ValueError("invalid decimal")
    value = Fraction(token)
    if (positive and value <= 0) or (nonnegative and value < 0):
        raise ValueError("amount out of range")
    return value


def _optional_exact(token, **kw):
    return None if token is None else exact(token, **kw)


def _text(value):
    if type(value) is not str or not value or value.strip() != value or len(value) > 512:
        raise ValueError("invalid identifier")
    return value


def _family(value):
    if value not in FAMILIES:
        raise ValueError("unreviewed venue family")


def _when(us, ns, optional=False):
    if us is None:
        if not optional or ns is not None:
            raise ValueError("a remainder needs floor microseconds")
        return
    if not isinstance(us, Instant):
        raise TypeError("expected Instant")
    if ns is not None and (type(ns) is not int or not 0 <= ns <= 999):
        raise ValueError("invalid nanosecond remainder")


def _count(value, label, *, minimum=0):
    if type(value) is not int or not minimum <= value < (1 << 63):
        raise ValueError("invalid " + label)
    return value


def _wire(instant):
    return None if instant is None else instant.to_wire()


def _instant(text):
    return None if text is None else Instant.from_wire(text)


def source_pair(stamp: dict | None) -> tuple[Instant | None, int | None]:
    """TIME-05 pair from normalized evidence time; coarser than 7 fraction digits keeps ns unknown."""
    if stamp is None:
        return None, None
    source = SourceTime.from_wire({"encoding": stamp["encoding"], "raw": stamp["raw"]})
    sample = source.sample
    if sample is None:
        raise ValueError("source time beyond nanosecond precision")
    return sample.instant, sample.remainder_ns if source.fraction_digits > 6 else None


class Freshness(str, Enum):
    FRESH = "fresh"
    STALE = "stale"
    FUTURE = "future"
    UNKNOWN = "unknown"


class TimeBasis(str, Enum):
    RECEIPT = "receipt"
    SOURCE = "source"


def freshness(us: Instant | None, ns: int | None, as_of: Instant, as_of_ns: int | None, *,
              max_age_us: int) -> Freshness:
    """Fresh only when age <= max_age_us is provable; unknown remainders fail closed to stale."""
    if type(max_age_us) is not int:
        raise TypeError("explicit integer max_age_us required")
    if max_age_us < 0:
        raise ValueError("negative max age")
    _when(as_of, as_of_ns)
    _when(us, ns, optional=True)
    if us is None:
        return Freshness.UNKNOWN
    if provably_before(as_of.unix_us, as_of_ns, us.unix_us, ns):
        return Freshness.FUTURE
    deadline = us.unix_us + max_age_us
    if as_of.unix_us != deadline:
        return Freshness.FRESH if as_of.unix_us < deadline else Freshness.STALE
    if ns is None or as_of_ns is None:
        return Freshness.STALE
    return Freshness.FRESH if as_of_ns <= ns else Freshness.STALE


@dataclass(frozen=True, slots=True)
class DepthLevel:
    price: str
    size: str
    time_us: Instant | None = None
    time_remainder_ns: int | None = None

    def __post_init__(self):
        exact(self.price, positive=True)
        exact(self.size, positive=True)
        _when(self.time_us, self.time_remainder_ns, optional=True)

    def to_wire(self):
        return [self.price, self.size, _wire(self.time_us), self.time_remainder_ns]

    @classmethod
    def from_wire(cls, row):
        price, size, when, ns = row
        return cls(price, size, _instant(when), ns)


@dataclass(frozen=True, slots=True)
class DepthSnapshot:
    """One bounded order-book response; it is not the whole book and not a recovered stream."""

    family: str
    instrument: str
    bids: tuple
    asks: tuple
    depth_limit: int
    received_us: Instant
    received_remainder_ns: int | None
    source: str
    source_us: Instant | None = None
    source_remainder_ns: int | None = None
    sequence: int | None = None
    trade_cursor: str | None = None

    def __post_init__(self):
        _family(self.family)
        _text(self.instrument)
        _text(self.source)
        _count(self.depth_limit, "depth limit", minimum=1)
        for levels in (self.bids, self.asks):
            if type(levels) is not tuple or not all(isinstance(lv, DepthLevel) for lv in levels):
                raise TypeError("depth levels must be a tuple of DepthLevel")
            if len(levels) > self.depth_limit:
                raise ValueError("excess depth")
        bids = [exact(lv.price) for lv in self.bids]
        asks = [exact(lv.price) for lv in self.asks]
        if any(a <= b for a, b in zip(bids, bids[1:])) or any(b <= a for a, b in zip(asks, asks[1:])):
            raise ValueError("disordered or duplicate depth levels")
        if not bids and not asks:
            raise ValueError("empty book")
        if bids and asks and bids[0] >= asks[0]:
            raise ValueError("crossed book")
        _when(self.received_us, self.received_remainder_ns)
        _when(self.source_us, self.source_remainder_ns, optional=True)
        if self.sequence is not None:
            _count(self.sequence, "sequence")
        if self.trade_cursor is not None:
            _text(self.trade_cursor)

    @property
    def truncated(self) -> bool:
        """A side filled its depth limit, so more levels may exist beyond what was observed."""
        return self.depth_limit in (len(self.bids), len(self.asks))

    def freshness(self, as_of: Instant, as_of_remainder_ns: int | None, *, max_age_us: int,
                  basis: TimeBasis = TimeBasis.RECEIPT) -> Freshness:
        if basis is TimeBasis.SOURCE:
            return freshness(self.source_us, self.source_remainder_ns, as_of, as_of_remainder_ns,
                             max_age_us=max_age_us)
        if basis is not TimeBasis.RECEIPT:
            raise TypeError("expected TimeBasis")
        return freshness(self.received_us, self.received_remainder_ns, as_of, as_of_remainder_ns,
                         max_age_us=max_age_us)

    def to_wire(self):
        return dict(family=self.family, instrument=self.instrument, depth_limit=self.depth_limit,
                    bids=[lv.to_wire() for lv in self.bids], asks=[lv.to_wire() for lv in self.asks],
                    received=[_wire(self.received_us), self.received_remainder_ns], source=self.source,
                    source_time=[_wire(self.source_us), self.source_remainder_ns],
                    sequence=self.sequence, trade_cursor=self.trade_cursor)

    @classmethod
    def from_wire(cls, d):
        return cls(d["family"], d["instrument"], tuple(map(DepthLevel.from_wire, d["bids"])),
                   tuple(map(DepthLevel.from_wire, d["asks"])), d["depth_limit"], _instant(d["received"][0]),
                   d["received"][1], d["source"], _instant(d["source_time"][0]), d["source_time"][1],
                   d["sequence"], d["trade_cursor"])


def depth_from_evidence(evidence: Evidence) -> DepthSnapshot:
    """Adapt a normalized public book response; receipt is the envelope observation (ns unknown)."""
    if not isinstance(evidence, Evidence) or evidence.topic != "book" or evidence.kind != "public_observation":
        raise ValueError("expected public book evidence")
    sides = {"bid": [], "ask": []}
    for row in evidence.rows:
        sides[row["side"]].append(DepthLevel(row["price"], row["size"], *source_pair(row["level_time"])))
    return DepthSnapshot(evidence.family, evidence.instrument, tuple(sides["bid"]), tuple(sides["ask"]),
                         evidence.depth_limit, evidence.observed, None, evidence.source,
                         *source_pair(evidence.snapshot_time), None, evidence.cursor)


@dataclass(frozen=True, slots=True)
class DepthWalk:
    side: OrderSide
    filled: Fraction
    cost: Fraction
    levels: int
    exhausted: bool
    truncated: bool
    best: Fraction | None

    @property
    def impact(self) -> Fraction:
        """Price impact already inside cost; never add a separate slippage charge on top."""
        if not self.filled:
            return Fraction(0)
        spread = self.cost - self.filled * self.best
        return spread if self.side is OrderSide.BUY else -spread


def walk(snapshot: DepthSnapshot, side: OrderSide, quantity) -> DepthWalk:
    """Exact visible-depth walk in whole base units. Evidence only: not a fill, queue or execution model."""
    if not isinstance(side, OrderSide):
        raise TypeError("expected OrderSide")
    if type(quantity) not in (int, Fraction):
        raise TypeError("exact quantity required")
    if quantity <= 0:
        raise ValueError("quantity must be positive")
    book = snapshot.asks if side is OrderSide.BUY else snapshot.bids
    remaining, filled, cost, used = Fraction(quantity), Fraction(0), Fraction(0), 0
    for level in book:
        if not remaining:
            break
        take = min(remaining, exact(level.size))
        cost += take * exact(level.price)
        filled += take
        remaining -= take
        used += 1
    exhausted = remaining > 0
    best = exact(book[0].price) if book else None
    return DepthWalk(side, filled, cost, used, exhausted, exhausted and len(book) == snapshot.depth_limit, best)


@dataclass(frozen=True, slots=True)
class TradePrint:
    trade_id: str
    price: str
    size: str
    native_side: str
    time_us: Instant | None
    time_remainder_ns: int | None

    def __post_init__(self):
        _text(self.trade_id)
        exact(self.price, positive=True)
        exact(self.size, positive=True)
        _text(self.native_side)
        _when(self.time_us, self.time_remainder_ns, optional=True)

    def to_wire(self):
        return [self.trade_id, self.price, self.size, self.native_side, _wire(self.time_us), self.time_remainder_ns]

    @classmethod
    def from_wire(cls, row):
        key, price, size, side, when, ns = row
        return cls(key, price, size, side, _instant(when), ns)


@dataclass(frozen=True, slots=True)
class TradeBatch:
    """One page of public prints. Numeric IDs are normalized ascending; a cursor is not a timestamp."""

    family: str
    instrument: str
    trades: tuple
    received_us: Instant
    received_remainder_ns: int | None
    source: str
    cursor: str | None = None

    def __post_init__(self):
        _family(self.family)
        _text(self.instrument)
        _text(self.source)
        if type(self.trades) is not tuple or not all(isinstance(t, TradePrint) for t in self.trades):
            raise TypeError("trades must be a tuple of TradePrint")
        if len({t.trade_id for t in self.trades}) != len(self.trades):
            raise ValueError("duplicate trade in batch")
        if self.numeric:
            ordered = tuple(sorted(self.trades, key=lambda t: int(t.trade_id)))
            object.__setattr__(self, "trades", ordered)
            for a, b in zip(ordered, ordered[1:]):
                if b.time_us is not None and a.time_us is not None and provably_before(
                        b.time_us.unix_us, b.time_remainder_ns, a.time_us.unix_us, a.time_remainder_ns):
                    raise ValueError("trade time order contradicts trade IDs")
        _when(self.received_us, self.received_remainder_ns)
        if self.cursor is not None:
            _text(self.cursor)

    @property
    def numeric(self) -> bool:
        return all(_UNSIGNED.fullmatch(t.trade_id) for t in self.trades)

    @property
    def id_gaps(self) -> tuple:
        """Missing numeric ID ranges inside this page; provider contiguity is unverified."""
        if not self.numeric:
            return ()
        ids = [int(t.trade_id) for t in self.trades]
        return tuple((str(a + 1), str(b - 1)) for a, b in zip(ids, ids[1:]) if b - a > 1)

    def to_wire(self):
        return dict(family=self.family, instrument=self.instrument, trades=[t.to_wire() for t in self.trades],
                    received=[_wire(self.received_us), self.received_remainder_ns], source=self.source,
                    cursor=self.cursor)

    @classmethod
    def from_wire(cls, d):
        return cls(d["family"], d["instrument"], tuple(map(TradePrint.from_wire, d["trades"])),
                   _instant(d["received"][0]), d["received"][1], d["source"], d["cursor"])


def trades_from_evidence(evidence: Evidence) -> TradeBatch:
    if not isinstance(evidence, Evidence) or evidence.topic != "trades" or evidence.kind != "public_observation":
        raise ValueError("expected public trade evidence")
    prints = tuple(TradePrint(r["trade_id"], r["price"], r["size"], r["native_side"], *source_pair(r["time"]))
                   for r in evidence.rows)
    return TradeBatch(evidence.family, evidence.instrument, prints, evidence.observed, None, evidence.source,
                      evidence.cursor)


class RateQuality(str, Enum):
    EXACT = "exact"
    ESTIMATE = "estimate"
    UNAVAILABLE = "unavailable"


class RateSource(str, Enum):
    ACCOUNT = "account"
    PUBLIC_SCHEDULE = "public_schedule"
    SIMULATED = "simulated"  # user-configured paper fee schedule (D4); always an estimate
    NONE = "none"


@dataclass(frozen=True, slots=True)
class FeeTier:
    name: str
    minimum_volume: str
    maker_rate: str
    taker_rate: str

    def __post_init__(self):
        _text(self.name)
        exact(self.minimum_volume, nonnegative=True)
        for rate in (self.maker_rate, self.taker_rate):
            if exact(rate, nonnegative=True) >= 1:
                raise ValueError("fee rate must be below 1")


# Coinbase Advanced (US) entry-level spot tier, published 2026-09-16. A public schedule: an estimate,
# never an account rate. Higher volume tiers were not recorded here.
COINBASE_US_INTRO = FeeTier("intro", "0", "0.005", "0.009")
COINBASE_US_INTRO_SOURCE = (
    "https://www.coinbase.com/blog/were-lowering-fees-for-many-active-traders-on-coinbase-advanced", "2026-09-16")


@dataclass(frozen=True, slots=True)
class VenueProfile:
    """Versioned venue/product rules. Unknown values stay None; account rates are never assumed."""

    family: str
    instrument: str
    base: str
    quote: str
    version: int
    effective_us: Instant
    effective_remainder_ns: int | None
    source: str
    status: str
    price_step: str
    base_step: str | None
    quote_step: str | None
    minimum_base: str | None
    minimum_quote: str | None
    minimum_cost: str | None
    fee_currency: str | None
    tiers: tuple
    tier: str | None
    rate_quality: RateQuality
    rate_source: RateSource
    flags: tuple = ()

    def __post_init__(self):
        _family(self.family)
        for value in (self.instrument, self.base, self.quote, self.source, self.status):
            _text(value)
        _count(self.version, "profile version", minimum=1)
        _when(self.effective_us, self.effective_remainder_ns)
        exact(self.price_step, positive=True)
        for step in (self.base_step, self.quote_step):
            _optional_exact(step, positive=True)
        for minimum in (self.minimum_base, self.minimum_quote, self.minimum_cost):
            _optional_exact(minimum, nonnegative=True)
        if self.fee_currency is not None:
            _text(self.fee_currency)
        if type(self.tiers) is not tuple or not all(isinstance(t, FeeTier) for t in self.tiers):
            raise TypeError("tiers must be a tuple of FeeTier")
        names = [t.name for t in self.tiers]
        floors = [exact(t.minimum_volume) for t in self.tiers]
        if len(set(names)) != len(names) or (floors and floors[0] != 0) or any(
                b <= a for a, b in zip(floors, floors[1:])):
            raise ValueError("invalid fee schedule")
        if self.tier is not None and self.tier not in names:
            raise ValueError("unknown fee tier")
        if not isinstance(self.rate_quality, RateQuality) or not isinstance(self.rate_source, RateSource):
            raise TypeError("expected RateQuality and RateSource")
        allowed = {RateQuality.EXACT: (RateSource.ACCOUNT,),
                   RateQuality.ESTIMATE: (RateSource.PUBLIC_SCHEDULE, RateSource.SIMULATED),
                   RateQuality.UNAVAILABLE: (RateSource.NONE,)}
        if self.rate_source not in allowed[self.rate_quality]:
            raise ValueError("only account evidence is exact; public schedules are estimates")
        if (self.rate_quality is RateQuality.UNAVAILABLE) != (not self.tiers) or (
                self.rate_quality is RateQuality.UNAVAILABLE and self.tier is not None):
            raise ValueError("unavailable rates carry no schedule; others need one")
        if self.rate_quality is RateQuality.EXACT and self.tier is None:
            raise ValueError("exact rates need a known tier")
        if type(self.flags) is not tuple or not all(
                type(f) is tuple and len(f) == 2 and _text(f[0]) and (f[1] is None or type(f[1]) is bool)
                for f in self.flags):
            raise ValueError("invalid product flags")

    def to_wire(self):
        return dict(family=self.family, instrument=self.instrument, base=self.base, quote=self.quote,
                    version=self.version, effective=[_wire(self.effective_us), self.effective_remainder_ns],
                    source=self.source, status=self.status, price_step=self.price_step, base_step=self.base_step,
                    quote_step=self.quote_step, minimum_base=self.minimum_base, minimum_quote=self.minimum_quote,
                    minimum_cost=self.minimum_cost, fee_currency=self.fee_currency,
                    tiers=[[t.name, t.minimum_volume, t.maker_rate, t.taker_rate] for t in self.tiers],
                    tier=self.tier, rate_quality=self.rate_quality.value, rate_source=self.rate_source.value,
                    flags=[list(f) for f in self.flags])

    @classmethod
    def from_wire(cls, d):
        return cls(d["family"], d["instrument"], d["base"], d["quote"], d["version"], _instant(d["effective"][0]),
                   d["effective"][1], d["source"], d["status"], d["price_step"], d["base_step"], d["quote_step"],
                   d["minimum_base"], d["minimum_quote"], d["minimum_cost"], d["fee_currency"],
                   tuple(FeeTier(*t) for t in d["tiers"]), d["tier"], RateQuality(d["rate_quality"]),
                   RateSource(d["rate_source"]), tuple(tuple(f) for f in d["flags"]))


def profile_from_evidence(evidence: Evidence, *, version: int, effective_us: Instant,
                          effective_remainder_ns: int | None, tiers: tuple = (), tier: str | None = None,
                          rate_quality: RateQuality = RateQuality.UNAVAILABLE,
                          rate_source: RateSource = RateSource.NONE, fee_currency: str | None = None) -> VenueProfile:
    """Product rules from public evidence. Kraken order steps are not derived from display precision."""
    if not isinstance(evidence, Evidence) or evidence.topic != "product" or evidence.kind != "public_observation":
        raise ValueError("expected public product evidence")
    row = evidence.rows[0]
    native, base, quote = _MARKETS[evidence.family]
    if evidence.family == CB:
        steps = (row["base_step"], row["quote_step"])
        minima = (row["minimum_base"], row["minimum_quote"], None)
        flags = tuple(sorted(row["flags"].items()))
    else:
        steps = (None, None)
        minima = (row["minimum_base"], None, row["minimum_cost"])
        flags = ()
    return VenueProfile(evidence.family, native, base, quote, version, effective_us, effective_remainder_ns,
                        evidence.source, row["status"], row["price_step"], *steps, *minima, fee_currency,
                        tuple(tiers), tier, rate_quality, rate_source, flags)


@dataclass(frozen=True, slots=True)
class FeeEstimate:
    amount: Fraction | None
    currency: str | None
    quality: RateQuality
    reason: str | None


def fee_estimate(profile: VenueProfile, notional, liquidity: str | None, *, base_quantity=None) -> FeeEstimate:
    """Spot percentage in the charged asset. Quantities are whole-asset fractions, not atoms."""
    if type(notional) not in (int, Fraction):
        raise TypeError("exact notional required")
    if notional < 0:
        raise ValueError("negative notional")
    if liquidity not in ("maker", "taker", None):
        raise ValueError("unknown liquidity label")
    def missing(reason):
        return FeeEstimate(None, profile.fee_currency, profile.rate_quality, reason)
    if profile.rate_quality is RateQuality.UNAVAILABLE:
        return missing("rates_unavailable")
    if liquidity is None:
        return missing("unknown_liquidity")
    if profile.tier is None:
        return missing("unknown_tier")
    tier = next(t for t in profile.tiers if t.name == profile.tier)
    rate = exact(tier.maker_rate if liquidity == "maker" else tier.taker_rate)
    if profile.fee_currency == profile.base:
        if base_quantity is None:
            return missing("base_quantity_required")
        if type(base_quantity) not in (int, Fraction) or base_quantity < 0:
            raise ValueError("exact nonnegative base quantity required")
        return FeeEstimate(Fraction(base_quantity) * rate, profile.base, profile.rate_quality, None)
    return FeeEstimate(Fraction(notional) * rate, profile.fee_currency, profile.rate_quality, None)


def base_sell_fee_bound(profile: VenueProfile, base_units: int, *, max_charges: int) -> int:
    """Upper bound in base atoms, not a reservation or a claim about venue rates.

    Only for fixed-profile percentage fees rounded up once per nonempty fill.
    The caller must enforce the charge count; a minimum order is not a minimum fill.
    """
    if any(type(n) is not int or n <= 0 for n in (base_units, max_charges)):
        raise ValueError('positive base units and charge bound required')
    if profile.fee_currency != profile.base:
        raise ValueError('base fee schedule required')
    rates = []
    for role in ('maker', 'taker'):
        unit = fee_estimate(profile, 0, role, base_quantity=1)
        if unit.amount is None:
            raise ValueError(unit.reason)
        rates.append(unit.amount)
    worst = max(rates)
    if not worst:
        return 0
    # Summing n ceilings adds at most n-1 atoms over one ceiling. Rates < 1
    # also cap each rounded fee at the corresponding executed base units.
    return min(base_units, ceil(base_units * worst) + max_charges - 1)


def conformance(profile: VenueProfile, quantity, price) -> str | None:
    """First increment or minimum a base-sized limit order would violate; None when none is known."""
    if type(quantity) not in (int, Fraction) or type(price) not in (int, Fraction):
        raise TypeError("exact quantity and price required")
    if quantity <= 0 or price <= 0:
        raise ValueError("quantity and price must be positive")
    if Fraction(price) % exact(profile.price_step):
        return "price_increment"
    if profile.base_step is None:
        return "unknown_base_increment"
    if Fraction(quantity) % exact(profile.base_step):
        return "base_increment"
    notional = Fraction(quantity) * price
    for minimum, value, reason in ((profile.minimum_base, quantity, "below_minimum_base"),
                                   (profile.minimum_quote, notional, "below_minimum_quote"),
                                   (profile.minimum_cost, notional, "below_minimum_cost")):
        if minimum is not None and value < exact(minimum):
            return reason
    return None