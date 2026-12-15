"""Offline paper preflight only. No matching, reservations, or exchange access."""

from dataclasses import replace
from fractions import Fraction
import re

from backend.allocations import AssetAllocation
from backend.capabilities import Action, PaperProfile, Scope, Status
from backend.exchange_evidence import CB, normalize
from backend.time_us import Instant


def _positive(token: str) -> Fraction:
    # Bound work and avoid float or ambient Decimal context rounding.
    if type(token) is not str or not re.fullmatch(r"[0-9]{1,128}(?:\.[0-9]{1,128})?", token):
        raise ValueError("expected plain decimal text")
    value = Fraction(token)
    if value <= 0:
        raise ValueError("expected positive quantity")
    return value


def _block(status: Status, reason: str) -> Status:
    return replace(status, reason=reason, max_units=None)


class PaperMarket:
    """One reviewed BTC/USD rule snapshot for a simulation, never a current grant."""

    def __init__(self, raw: str, *, base_scale: int):
        page = normalize(raw)
        if page.topic != "product" or page.kind != "public_observation" or page.instrument is None:
            raise ValueError("expected a public product snapshot")
        if type(base_scale) is not int or not 0 <= base_scale <= 128:
            raise ValueError("invalid paper base scale")
        self._product = page
        self._base_scale = base_scale

    def limit(self, profile: PaperProfile, scope: Scope, action: Action, now: Instant,
              *, price: str, size: str, post_only: bool = False) -> Status:
        """Check base-sized spot limits. Caps are in local base atomic units."""
        if self._product.family != scope.exchange:
            return Status("scope_mismatch")
        status = profile.check(scope, action, now)
        if not status.available:
            return status
        if action.kind != "product" or action.target != self._product.instrument:
            return _block(status, "product_mismatch")
        if action.operation not in ("limit.buy", "limit.sell"):
            return _block(status, "adapter_unsupported")
        if type(post_only) is not bool:
            raise ValueError("expected a boolean post-only instruction")
        quote_price, base = _positive(price), _positive(size)
        rule = self._product.rows[0]
        if now < self._product.observed:
            return _block(status, "rules_not_yet_observed")
        mode = rule["status"]
        if mode in ("offline", "cancel_only"):
            return _block(status, mode)
        if self._product.family == CB:
            flags = rule["flags"]
            for flag in ("is_disabled", "trading_disabled", "view_only", "cancel_only", "auction_mode"):
                if flags[flag]:
                    return _block(status, flag)
            if mode != "online" or None in flags.values():
                return _block(status, "rules_unknown")
            maker_only = flags["post_only"]
        else:
            if mode not in ("online", "limit_only", "post_only"):
                return _block(status, "rules_unknown")
            maker_only = mode == "post_only"
        if maker_only and not post_only:
            return _block(status, "post_only")
        if quote_price % _positive(rule["price_step"]):
            return _block(status, "price_step")
        cost = base * quote_price
        if base < Fraction(rule["minimum_base"]):
            return _block(status, "minimum_base")
        if self._product.family == CB:
            if base % _positive(rule["base_step"]):
                return _block(status, "base_step")
            if base > Fraction(rule["maximum_base"]):
                return _block(status, "maximum_base")
            if cost < Fraction(rule["minimum_quote"]):
                return _block(status, "minimum_quote")
            if cost > Fraction(rule["maximum_quote"]):
                return _block(status, "maximum_quote")
        else:
            digits = rule["lot_decimals"]
            if digits > 128 or (base * 10**digits).denominator != 1:
                return _block(status, "lot_precision")
            if cost < Fraction(rule["minimum_cost"]):
                return _block(status, "minimum_cost")
        units = base * 10**self._base_scale
        if units.denominator != 1:
            return _block(status, "local_precision")
        if status.max_units is not None and units > status.max_units:
            return _block(status, "unit_limit")
        return status


def allocation_status(profile: PaperProfile, scope: Scope, now: Instant, *,
                      parent_account: str, holding: AssetAllocation, units: int) -> Status:
    """Preview only. Caller supplies the parent's projection in the cap's atomic units."""
    if type(units) is not int or units <= 0:
        raise ValueError("expected positive integer units")
    if parent_account != scope.account:
        return Status("scope_mismatch")
    action = Action("asset", holding.asset, "allocate")
    status = profile.check(scope, action, now)
    if not status.available:
        return status
    if status.max_units is not None and units > status.max_units:
        return _block(status, "unit_limit")
    if units > holding.parent_free_units:
        return _block(status, "insufficient_free_units")
    return status
