from __future__ import annotations

import asyncio
import json
import math

import websockets

from backend.market_data import fetch_public_trades_since

COINBASE_FEED_URL = "wss://ws-feed.exchange.coinbase.com"
MAX_QUEUED_EVENTS = 100
HEARTBEAT_TIMEOUT_SECONDS = 5
TRADE_RECOVERY_RETRY_BASE_SECONDS = 5
TRADE_RECOVERY_RETRY_MAX_SECONDS = 30


class MarketEventQueue(asyncio.Queue):
    """Bounded event queue that retains diagnostics for locally evicted events."""

    def __init__(self, maxsize: int = MAX_QUEUED_EVENTS):
        super().__init__(maxsize=maxsize)
        self.subscription_id: str | None = None
        self._dropped_count = 0
        self._last_dropped_event: dict | None = None

    def set_subscription(self, subscription_id: str | None) -> None:
        if subscription_id != self.subscription_id:
            self.subscription_id = subscription_id
            self._dropped_count = 0
            self._last_dropped_event = None

    def record_drop(self, event: dict) -> None:
        data = event.get("data", {}) if isinstance(event, dict) else {}
        if not isinstance(data, dict):
            data = {}
        details = {
            "type": event.get("type") if isinstance(event, dict) else None,
            "exchange": data.get("exchange"),
            "symbol": data.get("symbol"),
            "trade_id": data.get("trade_id"),
            "sequence": data.get("sequence"),
        }
        if details["type"] == "market.trades_recovered":
            trades = data.get("trades", [])
            ids = [trade.get("trade_id") for trade in trades if isinstance(trade, dict)]
            if ids:
                details["trade_id_first"] = ids[0]
                details["trade_id_last"] = ids[-1]
        self._dropped_count += 1
        self._last_dropped_event = details

    def take_drop_notice(self) -> dict | None:
        if not self._dropped_count or self._last_dropped_event is None:
            return None
        count = self._dropped_count
        last_dropped = self._last_dropped_event
        self._dropped_count = 0
        self._last_dropped_event = None
        symbol = last_dropped.get("symbol")
        identity = " ".join(
            f"{name}={last_dropped[name]}"
            for name in ("trade_id", "sequence")
            if last_dropped.get(name) is not None
        )
        message = f"Local event queue overflow dropped {count} event(s); market data may be incomplete."
        if identity:
            message += f" Last dropped {last_dropped.get('type')} for {symbol}: {identity}."
        return {
            "type": "market.feed_status",
            "data": {
                "exchange": last_dropped.get("exchange") or "coinbase",
                "symbol": symbol,
                "status": "degraded",
                "message": message,
                "local_queue_drop": {
                    "count": count,
                    "subscription_id": self.subscription_id,
                    "last_dropped_event": last_dropped,
                },
            },
        }


def subscription_message(product_id: str) -> dict:
    return {
        "type": "subscribe",
        "product_ids": [product_id],
        "channels": ["ticker", "heartbeat"],
    }


def normalize_ticker_message(message: dict, expected_product: str) -> dict | None:
    if message.get("type") != "ticker" or message.get("product_id") != expected_product:
        return None
    try:
        data = {
            "exchange": "coinbase",
            "symbol": expected_product,
            "price": float(message["price"]),
            "last_size": float(message.get("last_size", 0)),
            "best_bid": float(message["best_bid"]) if message.get("best_bid") is not None else None,
            "best_ask": float(message["best_ask"]) if message.get("best_ask") is not None else None,
            "side": message.get("side"),
            "time": message["time"],
            "trade_id": int(message["trade_id"]) if message.get("trade_id") is not None else None,
            "sequence": int(message["sequence"]) if message.get("sequence") is not None else None,
        }
    except (KeyError, TypeError, ValueError):
        return None
    prices = (data["price"], data["last_size"], data["best_bid"], data["best_ask"])
    if any(value is not None and not math.isfinite(value) for value in prices):
        return None
    return {"type": "market.ticker", "data": data}


def _offer(queue: asyncio.Queue, message: dict) -> None:
    if queue.full():
        try:
            dropped = queue.get_nowait()
        except asyncio.QueueEmpty:
            pass
        else:
            if isinstance(queue, MarketEventQueue):
                queue.record_drop(dropped)
    try:
        queue.put_nowait(message)
    except asyncio.QueueFull:
        pass


def _feed_status(symbol: str, status: str, message: str | None = None) -> dict:
    return {
        "type": "market.feed_status",
        "data": {"exchange": "coinbase", "symbol": symbol, "status": status, "message": message},
    }


async def forward_market_events(websocket, output: asyncio.Queue) -> None:
    while True:
        event = await output.get()
        await websocket.send_json(event)
        if isinstance(output, MarketEventQueue):
            notice = output.take_drop_notice()
            if notice is not None:
                await websocket.send_json(notice)


async def _recover_trade_gap(product_id: str, last_trade_id: int, target_trade_id: int, output: asyncio.Queue) -> bool:
    _offer(output, _feed_status(product_id, "recovering", f"Recovering trades {last_trade_id + 1}–{target_trade_id}."))
    try:
        trades = await fetch_public_trades_since(product_id, last_trade_id, target_trade_id)
        expected_ids = list(range(last_trade_id + 1, target_trade_id + 1))
        actual_ids = [trade.get("trade_id") for trade in trades]
        if actual_ids != expected_ids:
            raise RuntimeError("Coinbase returned an incomplete or out-of-order trade recovery")
    except asyncio.CancelledError:
        raise
    except Exception as error:
        _offer(output, _feed_status(
            product_id,
            "error",
            f"Trade gap {last_trade_id + 1}–{target_trade_id} could not be recovered; data is incomplete: {error}",
        ))
        return False

    _offer(output, {
        "type": "market.trades_recovered",
        "data": {"exchange": "coinbase", "symbol": product_id, "trades": trades},
    })
    _offer(output, _feed_status(product_id, "connected", f"Recovered {len(trades)} missed trade(s)."))
    return True


def _sequence_number(message: dict) -> int | None:
    try:
        sequence = int(message["sequence"])
    except (KeyError, TypeError, ValueError):
        return None
    return sequence if sequence >= 0 else None


def _trade_id(message: dict) -> int | None:
    try:
        trade_id = int(message["trade_id"] if message.get("type") == "ticker" else message["last_trade_id"])
    except (KeyError, TypeError, ValueError):
        return None
    return trade_id if trade_id >= 0 else None


async def stream_coinbase_ticker(product_id: str, output: asyncio.Queue) -> None:
    """Forward ticker events, use heartbeats to detect stale/gapped data, and replay public trades."""
    retry_delay = 1
    last_sequence = None
    last_trade_id = None
    recovery_retry_at = 0.0
    recovery_retry_delay = TRADE_RECOVERY_RETRY_BASE_SECONDS

    async def recover_trade_gap(target_trade_id: int) -> bool:
        nonlocal recovery_retry_at, recovery_retry_delay
        now = asyncio.get_running_loop().time()
        if now < recovery_retry_at:
            return False
        recovered = await _recover_trade_gap(product_id, last_trade_id, target_trade_id, output)
        if recovered:
            recovery_retry_at = 0.0
            recovery_retry_delay = TRADE_RECOVERY_RETRY_BASE_SECONDS
            return True
        recovery_retry_at = asyncio.get_running_loop().time() + recovery_retry_delay
        recovery_retry_delay = min(recovery_retry_delay * 2, TRADE_RECOVERY_RETRY_MAX_SECONDS)
        return False

    while True:
        _offer(output, _feed_status(product_id, "connecting"))
        try:
            async with websockets.connect(
                COINBASE_FEED_URL,
                open_timeout=10,
                close_timeout=5,
                ping_interval=20,
            ) as connection:
                await connection.send(json.dumps(subscription_message(product_id)))
                last_sequence = None
                has_heartbeat = False
                sequence_gap_pending = False
                loop = asyncio.get_running_loop()
                last_heartbeat_at = loop.time()
                while True:
                    remaining = HEARTBEAT_TIMEOUT_SECONDS - (loop.time() - last_heartbeat_at)
                    if remaining <= 0:
                        _offer(output, _feed_status(
                            product_id, "stale", f"No Coinbase heartbeat received for {HEARTBEAT_TIMEOUT_SECONDS} seconds."
                        ))
                        raise TimeoutError("Coinbase heartbeat timed out")
                    try:
                        raw = await asyncio.wait_for(connection.recv(), timeout=remaining)
                    except TimeoutError:
                        _offer(output, _feed_status(
                            product_id, "stale", f"No Coinbase heartbeat received for {HEARTBEAT_TIMEOUT_SECONDS} seconds."
                        ))
                        raise
                    try:
                        message = json.loads(raw)
                    except (json.JSONDecodeError, TypeError):
                        continue
                    if not isinstance(message, dict):
                        continue

                    if message.get("type") == "subscriptions":
                        ticker_subscribed = any(
                            channel.get("name") == "ticker"
                            and product_id in channel.get("product_ids", [])
                            for channel in message.get("channels", [])
                            if isinstance(channel, dict)
                        )
                        if not ticker_subscribed:
                            _offer(output, _feed_status(product_id, "error", "Coinbase did not confirm the ticker subscription."))
                            return
                    elif message.get("type") == "error":
                        detail = str(message.get("message", "Coinbase rejected the ticker subscription"))
                        _offer(output, _feed_status(product_id, "error", detail))
                        return
                    elif message.get("type") == "heartbeat":
                        if message.get("product_id") != product_id:
                            continue
                        last_heartbeat_at = loop.time()
                        retry_delay = 1
                        sequence = _sequence_number(message)
                        sequence_gap = (
                            sequence is not None and last_sequence is not None and sequence > last_sequence + 1
                        )
                        if sequence is not None and (last_sequence is None or sequence > last_sequence):
                            last_sequence = sequence
                        if sequence_gap:
                            sequence_gap_pending = True
                        heartbeat_trade_id = _trade_id(message)
                        if heartbeat_trade_id is None:
                            continue
                        if last_trade_id is None:
                            last_trade_id = heartbeat_trade_id
                            has_heartbeat = True
                            _offer(output, _feed_status(product_id, "connected"))
                        elif heartbeat_trade_id > last_trade_id:
                            if await recover_trade_gap(heartbeat_trade_id):
                                last_trade_id = heartbeat_trade_id
                                has_heartbeat = True
                                sequence_gap_pending = False
                        elif sequence_gap_pending:
                            sequence_gap_pending = False
                            has_heartbeat = True
                            _offer(output, _feed_status(
                                product_id, "connected", "Heartbeat confirms no missed trade IDs."
                            ))
                        elif not has_heartbeat:
                            has_heartbeat = True
                            _offer(output, _feed_status(product_id, "connected"))
                    else:
                        event = normalize_ticker_message(message, product_id)
                        if event is None:
                            continue
                        sequence = _sequence_number(message)
                        sequence_gap = (
                            sequence is not None and last_sequence is not None and sequence > last_sequence + 1
                        )
                        if sequence is not None and (last_sequence is None or sequence > last_sequence):
                            last_sequence = sequence
                        ticker_trade_id = event["data"]["trade_id"]
                        if ticker_trade_id is None:
                            if sequence_gap:
                                sequence_gap_pending = True
                                _offer(output, _feed_status(
                                    product_id, "recovering", "Sequence gap detected; checking trade IDs."
                                ))
                            _offer(output, event)
                        elif last_trade_id is None:
                            last_trade_id = ticker_trade_id
                            if sequence_gap:
                                sequence_gap_pending = True
                                _offer(output, _feed_status(
                                    product_id, "recovering", "Sequence gap detected; checking trade IDs."
                                ))
                            _offer(output, event)
                        elif ticker_trade_id <= last_trade_id:
                            if sequence_gap:
                                sequence_gap_pending = True
                                _offer(output, _feed_status(
                                    product_id, "recovering", "Sequence gap detected; checking trade IDs."
                                ))
                            continue
                        elif ticker_trade_id == last_trade_id + 1:
                            if sequence_gap:
                                sequence_gap_pending = True
                                _offer(output, _feed_status(product_id, "recovering", "Sequence gap detected; checking trade IDs."))
                            last_trade_id = ticker_trade_id
                            _offer(output, event)
                            if sequence_gap and has_heartbeat:
                                sequence_gap_pending = False
                                _offer(output, _feed_status(product_id, "connected", "No missed trade IDs were found."))
                        elif await recover_trade_gap(ticker_trade_id):
                            last_trade_id = ticker_trade_id
                            sequence_gap_pending = False
                _offer(output, _feed_status(product_id, "reconnecting", "Coinbase ticker stream closed."))
                await asyncio.sleep(retry_delay)
                retry_delay = min(retry_delay * 2, 30)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            _offer(output, _feed_status(product_id, "reconnecting", str(error)))
            await asyncio.sleep(retry_delay)
            retry_delay = min(retry_delay * 2, 30)
