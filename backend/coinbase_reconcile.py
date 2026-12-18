"""Find a submitted Coinbase order again by its client_order_id after an uncertain submit.

Pure logic, no network and no credentials. The caller supplies ``fetch_page``, a callable
that receives a cursor (``None`` for the first page) and returns one decoded List Orders
response (``GET /api/v3/brokerage/orders/historical/batch``): a mapping with ``orders``,
``has_next`` and ``cursor``. List Orders has no client_order_id filter, so every page is read
and matched on the client side.

Results never decide what to do next. A candidate is only a suggestion for a person to review;
it is never adopted automatically.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Callable, Mapping

EXACT_MATCH = "exact_match"
EXACT_MATCH_ANOMALY = "exact_match_anomaly"  # more than one order carries the client_order_id
CANDIDATES = "candidates"  # no exact match; similar orders found, human review required
NONE_AFTER_FULL_SCAN = "none_after_full_scan"
SCAN_INCOMPLETE = "scan_incomplete"  # a page failed, was malformed, repeated a cursor, or hit the page cap

DEFAULT_MAX_PAGES = 100

FetchPage = Callable[[str | None], Mapping]


@dataclass(frozen=True)
class SubmittedOrder:
    """What we know about the order we tried to submit."""

    client_order_id: str
    product_id: str
    side: str  # "BUY" or "SELL"
    submitted_at: datetime  # timezone-aware
    base_size: Decimal | str | None = None
    quote_size: Decimal | str | None = None
    window_before: timedelta = timedelta(minutes=5)
    window_after: timedelta = timedelta(minutes=30)


@dataclass(frozen=True)
class ReconcileResult:
    status: str
    exact_matches: tuple[dict, ...] = ()
    candidates: tuple[dict, ...] = ()
    pages_read: int = 0
    orders_scanned: int = 0
    scan_complete: bool = False
    reason: str = ""
    notes: tuple[str, ...] = field(default=())

    @property
    def needs_human_review(self) -> bool:
        return self.status != EXACT_MATCH

    def summary(self) -> dict:
        """A JSON-friendly summary with IDs only, no full order objects."""
        return {
            "status": self.status,
            "exact_match_order_ids": [o.get("order_id") for o in self.exact_matches],
            "candidate_order_ids": [o.get("order_id") for o in self.candidates],
            "pages_read": self.pages_read,
            "orders_scanned": self.orders_scanned,
            "scan_complete": self.scan_complete,
            "needs_human_review": self.needs_human_review,
            "reason": self.reason,
            "notes": list(self.notes),
        }


def _decimal(value) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, Decimal):
        return value if value.is_finite() else None
    if isinstance(value, int):
        return Decimal(value)
    if isinstance(value, str):
        try:
            parsed = Decimal(value.strip())
        except InvalidOperation:
            return None
        return parsed if parsed.is_finite() else None
    return None  # floats are refused: sizes must be exact strings or Decimals


def parse_time(value) -> datetime | None:
    """Parse a Coinbase RFC 3339 timestamp (nanosecond fractions allowed) to aware UTC."""
    if not isinstance(value, str) or not value:
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    # Python accepts at most microseconds; trim longer fractions.
    if "." in text:
        head, rest = text.split(".", 1)
        digits = ""
        index = 0
        while index < len(rest) and rest[index].isdigit():
            digits += rest[index]
            index += 1
        text = head + "." + (digits[:6] or "0") + rest[index:]
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc)


def order_sizes(order: Mapping) -> tuple[Decimal | None, Decimal | None, Decimal | None]:
    """Return (base_size, quote_size, limit_price) from the first order_configuration entry."""
    config = order.get("order_configuration")
    if not isinstance(config, Mapping):
        return None, None, None
    for body in config.values():
        if not isinstance(body, Mapping):
            continue
        base = _decimal(body.get("base_size"))
        quote = _decimal(body.get("quote_size"))
        price = _decimal(body.get("limit_price"))
        # Some responses carry the size in "size" plus size_in_quote instead.
        size = _decimal(body.get("size"))
        if size is not None:
            if body.get("size_in_quote") is True or order.get("size_in_quote") is True:
                quote = quote if quote is not None else size
            else:
                base = base if base is not None else size
        return base, quote, price
    return None, None, None


def _size_matches(order: Mapping, submitted: SubmittedOrder) -> bool | None:
    """True/False when comparable; None when the sizes cannot be compared."""
    base, quote, price = order_sizes(order)
    want_base = _decimal(submitted.base_size)
    want_quote = _decimal(submitted.quote_size)
    compared = False
    if want_base is not None and base is not None:
        compared = True
        if base == want_base:
            return True
    if want_quote is not None and quote is not None:
        compared = True
        if quote == want_quote:
            return True
    # Cross comparison through the limit price, e.g. we sent quote_size, the order shows base_size.
    if price is not None and price > 0:
        if want_quote is not None and base is not None and quote is None:
            compared = True
            if base * price == want_quote:
                return True
        if want_base is not None and quote is not None and base is None:
            compared = True
            if quote / price == want_base:
                return True
    return False if compared else None


def scan_orders(fetch_page: FetchPage, *, max_pages: int = DEFAULT_MAX_PAGES) -> tuple[list[dict], int, str]:
    """Read every List Orders page. Returns (orders, pages_read, error); error is "" when complete."""
    if not isinstance(max_pages, int) or isinstance(max_pages, bool) or max_pages < 1:
        raise ValueError("max_pages must be a positive integer")
    orders: list[dict] = []
    cursor: str | None = None
    seen_cursors: set[str] = set()
    pages = 0
    while True:
        if pages >= max_pages:
            return orders, pages, f"page cap of {max_pages} reached before has_next became false"
        try:
            page = fetch_page(cursor)
        except Exception as error:  # the caller decides how its transport fails
            return orders, pages, f"page fetch failed: {type(error).__name__}: {error}"
        pages += 1
        if not isinstance(page, Mapping):
            return orders, pages, "page is not a JSON object"
        rows = page.get("orders")
        if not isinstance(rows, list) or any(not isinstance(row, Mapping) for row in rows):
            return orders, pages, "page has no orders list"
        orders.extend(dict(row) for row in rows)
        has_next = page.get("has_next", False)
        if not isinstance(has_next, bool):
            return orders, pages, "has_next is not a boolean"
        if not has_next:
            return orders, pages, ""
        next_cursor = page.get("cursor")
        if not isinstance(next_cursor, str) or not next_cursor:
            return orders, pages, "has_next is true but cursor is empty"
        if next_cursor in seen_cursors or next_cursor == cursor:
            return orders, pages, "cursor repeated; pagination is not advancing"
        seen_cursors.add(next_cursor)
        cursor = next_cursor


def reconcile(submitted: SubmittedOrder, fetch_page: FetchPage, *, max_pages: int = DEFAULT_MAX_PAGES) -> ReconcileResult:
    """Scan all pages and classify what was found for ``submitted``."""
    if not submitted.client_order_id:
        raise ValueError("client_order_id is required")
    if submitted.submitted_at.tzinfo is None:
        raise ValueError("submitted_at must be timezone-aware")
    orders, pages, error = scan_orders(fetch_page, max_pages=max_pages)
    notes: list[str] = []

    exact = tuple(o for o in orders if o.get("client_order_id") == submitted.client_order_id)
    if len(exact) > 1:
        ids = {o.get("order_id") for o in exact}
        detail = "same order_id repeated across pages" if len(ids) == 1 else "different order_ids"
        return ReconcileResult(EXACT_MATCH_ANOMALY, exact, (), pages, len(orders), not error,
                               f"{len(exact)} orders carry client_order_id ({detail})"
                               + (f"; scan incomplete: {error}" if error else ""), tuple(notes))
    if len(exact) == 1:
        if error:
            notes.append(f"scan incomplete: {error}")
        return ReconcileResult(EXACT_MATCH, exact, (), pages, len(orders), not error,
                               "one order carries the client_order_id", tuple(notes))

    if error:
        return ReconcileResult(SCAN_INCOMPLETE, (), (), pages, len(orders), False,
                               f"{error}; no exact match in the pages read, later pages unread", tuple(notes))

    start = submitted.submitted_at - submitted.window_before
    end = submitted.submitted_at + submitted.window_after
    candidates = []
    for order in orders:
        if order.get("product_id") != submitted.product_id or order.get("side") != submitted.side:
            continue
        created = parse_time(order.get("created_time"))
        if created is None:
            notes.append(f"order {order.get('order_id')} has an unreadable created_time; not a candidate")
            continue
        if not (start <= created <= end):
            continue
        size_ok = _size_matches(order, submitted)
        if size_ok is None:
            notes.append(f"order {order.get('order_id')} size not comparable; not a candidate")
            continue
        if size_ok:
            candidates.append(order)
    if candidates:
        return ReconcileResult(CANDIDATES, (), tuple(candidates), pages, len(orders), True,
                               "no exact client_order_id match; similar orders need human review and are not adopted",
                               tuple(notes))
    return ReconcileResult(NONE_AFTER_FULL_SCAN, (), (), pages, len(orders), True,
                           "no exact match and no similar order in the full scan", tuple(notes))
