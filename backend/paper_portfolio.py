"""In-memory paper portfolio state; no execution or persistence semantics."""

from __future__ import annotations

from contracts import PaperPortfolioSnapshot


class PaperPortfolioState:
    """Hold one validated paper snapshot per service instance."""

    def __init__(self) -> None:
        self._snapshot: PaperPortfolioSnapshot | None = None

    def replace_snapshot(
        self,
        snapshot: PaperPortfolioSnapshot | dict[str, object],
    ) -> None:
        """Validate and replace state from an explicitly supplied paper snapshot."""
        payload = (
            snapshot.model_dump(mode="python")
            if isinstance(snapshot, PaperPortfolioSnapshot)
            else snapshot
        )
        self._snapshot = PaperPortfolioSnapshot.model_validate(payload)

    def get_snapshot(self) -> PaperPortfolioSnapshot | None:
        if self._snapshot is None:
            return None
        return self._snapshot.model_copy(deep=True)
