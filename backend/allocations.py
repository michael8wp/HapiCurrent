"""Read-only allocation projections. No transfer commands or funding authority."""


from dataclasses import dataclass

import re


def weekly_prompt_units(*, target_units: int, actual_units: int,
                        outstanding_growth_units: int | None, enabled: bool) -> int | None:
    """All values use the same valuation unit and scale, not raw token quantities.

    Caller supplies only the remaining target increase attributable to independent
    parent growth, net of prior funding. None means attribution is unavailable.
    This is an advisory ceiling, never an instruction to move money.
    """
    if type(enabled) is not bool:
        raise ValueError("expected explicit notification preference")
    for value in (target_units, actual_units):
        _quantity(value)
    if outstanding_growth_units is not None:
        _quantity(outstanding_growth_units)
    if not enabled or outstanding_growth_units is None:
        return None
    amount = min(target_units - actual_units, outstanding_growth_units)
    return amount if amount > 0 else None


def _quantity(value: int) -> None:
    if type(value) is not int or value < 0:
        raise ValueError("expected nonnegative integer units")


@dataclass(frozen=True, slots=True)
class BotShare:
    bot_id: str
    free_units: int
    reserved_units: int

    def __post_init__(self) -> None:
        if not isinstance(self.bot_id, str) or not re.fullmatch(r"\S+", self.bot_id):
            raise ValueError("invalid bot ID")
        _quantity(self.free_units)
        _quantity(self.reserved_units)


@dataclass(frozen=True, slots=True)
class AssetAllocation:
    """One parent's disjoint balances for one asset. Reserved overlaps allocated."""

    asset: str
    decimal_places: int
    parent_free_units: int
    parent_reserved_units: int
    bots: tuple[BotShare, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.asset, str) or not re.fullmatch(r"[A-Z0-9]+", self.asset):
            raise ValueError("invalid asset")
        _quantity(self.decimal_places)
        _quantity(self.parent_free_units)
        _quantity(self.parent_reserved_units)
        if not isinstance(self.bots, tuple) or not all(isinstance(b, BotShare) for b in self.bots):
            raise ValueError("expected immutable bot shares")
        if len({b.bot_id for b in self.bots}) != len(self.bots):
            raise ValueError("duplicate bot allocation")

    @property
    def allocated_units(self) -> int:
        return sum(bot.free_units + bot.reserved_units for bot in self.bots)

    @property
    def reserved_units(self) -> int:
        return self.parent_reserved_units + sum(bot.reserved_units for bot in self.bots)

    @property
    def total_units(self) -> int:
        return self.parent_free_units + self.parent_reserved_units + self.allocated_units

    def bot_free_units(self, bot_id: str) -> int:
        for bot in self.bots:
            if bot.bot_id == bot_id:
                return bot.free_units
        raise KeyError(bot_id)
