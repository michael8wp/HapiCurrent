from __future__ import annotations

import asyncio
import json
import math
import re
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

GRANULARITY_SECONDS = {
    "1m": 60,
    "5m": 300,
    "15m": 900,
    "1h": 3600,
    "4h": 14400,
    "1d": 86400,
}
COINBASE_SOURCE_TIMEFRAME = {"4h": "1h"}
PRODUCT_ID_PATTERN = re.compile(r"^[A-Z0-9]{2,15}-[A-Z0-9]{2,15}$")
CURRENCY_CODE_PATTERN = re.compile(r"^[A-Z0-9]{2,15}$")
PUBLIC_CANDLES_URL = "https://api.exchange.coinbase.com/products/{product_id}/candles"
PUBLIC_PRODUCTS_URL = "https://api.exchange.coinbase.com/products"
PUBLIC_TRADES_URL = "https://api.exchange.coinbase.com/products/{product_id}/trades"
TRADE_PAGE_LIMIT = 1000
MAX_TRADE_BACKFILL = 10_000
MAX_TRADE_BACKFILL_PAGES = (MAX_TRADE_BACKFILL // TRADE_PAGE_LIMIT) + 1


def validate_quote_currency(quote_currency: str) -> bool:
    return bool(CURRENCY_CODE_PATTERN.fullmatch(quote_currency))


def normalize_coinbase_products(rows: list, quote_currency: str) -> list[dict]:
    """Return a stable, safe list of online products for one quote currency."""
    if not validate_quote_currency(quote_currency):
        raise ValueError(f"Invalid quote currency: {quote_currency}")
    products = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        product_id = row.get("id")
        base_currency = row.get("base_currency")
        row_quote = row.get("quote_currency")
        status = row.get("status")
        if (
            not isinstance(product_id, str)
            or not validate_product_id(product_id)
            or not isinstance(base_currency, str)
            or not validate_quote_currency(base_currency)
            or row_quote != quote_currency
            or product_id != f"{base_currency}-{quote_currency}"
            or status != "online"
        ):
            continue
        display_name = row.get("display_name")
        products.append({
            "id": product_id,
            "base_currency": base_currency,
            "quote_currency": quote_currency,
            "display_name": display_name if isinstance(display_name, str) and display_name else product_id,
            "status": status,
        })
    return sorted(products, key=lambda product: product["id"])


def _fetch_products_sync(quote_currency: str) -> list[dict]:
    request = Request(
        PUBLIC_PRODUCTS_URL,
        headers={"User-Agent": "HapiCurrent/0.1", "Accept": "application/json"},
    )
    try:
        with urlopen(request, timeout=12) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except HTTPError as error:
        raise RuntimeError(f"Coinbase product catalog returned HTTP {error.code}") from error
    except URLError as error:
        raise RuntimeError(f"Coinbase product catalog request failed: {error.reason}") from error
    if not isinstance(payload, list):
        raise RuntimeError("Coinbase returned an unexpected product catalog response")
    return normalize_coinbase_products(payload, quote_currency)


async def fetch_public_products(quote_currency: str) -> list[dict]:
    return await asyncio.to_thread(_fetch_products_sync, quote_currency)


def normalize_coinbase_candles(rows: list, timeframe: str) -> list[dict]:
    """Normalize Coinbase Exchange candle rows [time, low, high, open, close, volume]."""
    if timeframe not in GRANULARITY_SECONDS:
        raise ValueError(f"Unsupported timeframe: {timeframe}")
    normalized = []
    for row in rows:
        if not isinstance(row, (list, tuple)) or len(row) < 6:
            continue
        timestamp, low, high, open_price, close, volume = row[:6]
        normalized.append({
            "time": int(timestamp),
            "open": float(open_price),
            "high": float(high),
            "low": float(low),
            "close": float(close),
            "volume": float(volume),
        })
    return sorted(normalized, key=lambda candle: candle["time"])


def aggregate_candles(candles: list[dict], target_seconds: int) -> list[dict]:
    """Combine ascending source candles into larger UTC-aligned buckets."""
    buckets: dict[int, dict] = {}
    for candle in sorted(candles, key=lambda item: item["time"]):
        bucket_time = (candle["time"] // target_seconds) * target_seconds
        aggregate = buckets.get(bucket_time)
        if aggregate is None:
            buckets[bucket_time] = {
                "time": bucket_time,
                "open": candle["open"],
                "high": candle["high"],
                "low": candle["low"],
                "close": candle["close"],
                "volume": candle["volume"],
            }
        else:
            aggregate["high"] = max(aggregate["high"], candle["high"])
            aggregate["low"] = min(aggregate["low"], candle["low"])
            aggregate["close"] = candle["close"]
            aggregate["volume"] += candle["volume"]
    return list(buckets.values())


def _fetch_candles_sync(product_id: str, timeframe: str, limit: int) -> list[dict]:
    seconds = GRANULARITY_SECONDS[timeframe]
    source_timeframe = COINBASE_SOURCE_TIMEFRAME.get(timeframe, timeframe)
    source_seconds = GRANULARITY_SECONDS[source_timeframe]
    source_limit = min(limit * (seconds // source_seconds), 300)
    end = int(time.time())
    start = end - (source_seconds * source_limit)
    query = urlencode({"granularity": source_seconds, "start": start, "end": end})
    url = PUBLIC_CANDLES_URL.format(product_id=product_id)
    request = Request(
        f"{url}?{query}",
        headers={"User-Agent": "HapiCurrent/0.1", "Accept": "application/json"},
    )
    try:
        with urlopen(request, timeout=12) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except HTTPError as error:
        raise RuntimeError(f"Coinbase market data returned HTTP {error.code}") from error
    except URLError as error:
        raise RuntimeError(f"Coinbase market data request failed: {error.reason}") from error
    if not isinstance(payload, list):
        raise RuntimeError("Coinbase returned an unexpected candle response")
    candles = normalize_coinbase_candles(payload, source_timeframe)
    if source_timeframe != timeframe:
        candles = aggregate_candles(candles, seconds)
    return candles[-limit:]


async def fetch_public_candles(product_id: str, timeframe: str, limit: int) -> list[dict]:
    return await asyncio.to_thread(_fetch_candles_sync, product_id, timeframe, limit)


def normalize_coinbase_trade(row: dict, product_id: str) -> dict | None:
    if not isinstance(row, dict):
        return None
    try:
        trade_id = int(row["trade_id"])
        price = float(row["price"])
        size = float(row["size"])
        timestamp = row["time"]
        side = row["side"]
    except (KeyError, TypeError, ValueError):
        return None
    if (
        trade_id < 0 or not math.isfinite(price) or price <= 0
        or not math.isfinite(size) or size < 0
        or not isinstance(timestamp, str) or not timestamp
        or side not in {"buy", "sell"}
    ):
        return None
    return {
        "exchange": "coinbase",
        "symbol": product_id,
        "price": price,
        "last_size": size,
        "best_bid": None,
        "best_ask": None,
        "side": side,
        "time": timestamp,
        "trade_id": trade_id,
        "sequence": None,
    }


def _fetch_public_trades_since_sync(product_id: str, last_trade_id: int, target_trade_id: int) -> list[dict]:
    if not validate_product_id(product_id):
        raise ValueError(f"Invalid Coinbase product ID: {product_id}")
    if target_trade_id <= last_trade_id:
        return []
    missing_count = target_trade_id - last_trade_id
    if missing_count > MAX_TRADE_BACKFILL:
        raise RuntimeError(f"Trade gap of {missing_count} exceeds the {MAX_TRADE_BACKFILL}-trade recovery limit")

    url = PUBLIC_TRADES_URL.format(product_id=product_id)
    cursor = None
    seen_cursors = set()
    recovered: dict[int, dict] = {}
    for _ in range(MAX_TRADE_BACKFILL_PAGES):
        query = {"limit": TRADE_PAGE_LIMIT}
        if cursor is not None:
            query["after"] = cursor
        request = Request(
            f"{url}?{urlencode(query)}",
            headers={"User-Agent": "HapiCurrent/0.1", "Accept": "application/json"},
        )
        try:
            with urlopen(request, timeout=12) as response:
                payload = json.loads(response.read().decode("utf-8"))
                next_cursor = response.headers.get("CB-AFTER")
        except HTTPError as error:
            raise RuntimeError(f"Coinbase trade history returned HTTP {error.code}") from error
        except URLError as error:
            raise RuntimeError(f"Coinbase trade history request failed: {error.reason}") from error
        if not isinstance(payload, list):
            raise RuntimeError("Coinbase returned an unexpected trade history response")

        page_ids = []
        for row in payload:
            normalized = normalize_coinbase_trade(row, product_id)
            if normalized is None:
                continue
            trade_id = normalized["trade_id"]
            page_ids.append(trade_id)
            if last_trade_id < trade_id <= target_trade_id:
                recovered[trade_id] = normalized
        if page_ids and min(page_ids) <= last_trade_id:
            break
        if not page_ids:
            break
        cursor = str(next_cursor) if next_cursor is not None else str(min(page_ids))
        if cursor in seen_cursors:
            break
        seen_cursors.add(cursor)

    expected_ids = set(range(last_trade_id + 1, target_trade_id + 1))
    if recovered.keys() < expected_ids:
        missing = sorted(expected_ids - recovered.keys())
        raise RuntimeError(f"Coinbase trade history could not recover {len(missing)} trade(s) in the gap")
    return [recovered[trade_id] for trade_id in sorted(expected_ids)]


async def fetch_public_trades_since(product_id: str, last_trade_id: int, target_trade_id: int) -> list[dict]:
    return await asyncio.to_thread(_fetch_public_trades_since_sync, product_id, last_trade_id, target_trade_id)


def validate_product_id(product_id: str) -> bool:
    return bool(PRODUCT_ID_PATTERN.fullmatch(product_id))
