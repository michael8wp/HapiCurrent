from __future__ import annotations

import asyncio
import sqlite3
import hashlib
import secrets
import json
from dataclasses import asdict
from pydantic import BaseModel, ConfigDict, Field
import os
from datetime import datetime, timezone
from pathlib import Path
from decimal import Decimal

import uvicorn
from fastapi import Request, Depends, FastAPI, HTTPException, Query, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from backend.market_data import (
    GRANULARITY_SECONDS,
    fetch_public_candles,
    fetch_public_products,
    validate_product_id,
    validate_quote_currency,
)
from backend.market_stream import (
    MAX_QUEUED_EVENTS,
    MarketEventQueue,
    forward_market_events,
    stream_coinbase_ticker,
)
from backend.paper_portfolio import PaperPortfolioState
from backend.sqlite_books import SQLiteBooks
from backend.risk import evaluate_risk
from backend.strategy import STRATEGY_ID, evaluate_xrp_long_breakout_outcome, stale_timeframes
from contracts import (
    RiskEvaluationRouteRequest,
    StrategyEvaluationRequest,
    StrategyEvaluationResponse,
    MarketCandle,
    PaperBalance,
    PaperPortfolioSnapshot,
)

BASE_DIR = Path(__file__).resolve().parent
FRONTEND_DIR = BASE_DIR / "frontend"


def get_paper_portfolio_state(request: Request) -> PaperPortfolioState:
    state = request.app.state
    if state.selected_book is None:
        return state.paper_portfolio
    opening = state.books.snapshot(*state.selected_book)
    view = PaperPortfolioState()
    if opening is None:
        return view
    # v1 exposes numeric balances. Refuse an inexact decimal round trip.
    balances = []
    for row in opening.balances:
        exact = Decimal(f"{row.units}e-{row.decimal_places}")
        value = float(exact)
        if Decimal(str(value)) != exact:
            raise HTTPException(409, "Opening balance cannot be represented by v1")
        balances.append(PaperBalance(asset=row.asset, available=value, locked=0))
    try:
        as_of = opening.event.processed_time_us.to_datetime()
    except OverflowError as error:
        raise HTTPException(409, "Opening time outside v1 calendar range") from error
    view.replace_snapshot(PaperPortfolioSnapshot(
        mode="paper", as_of=as_of, cash_balances=balances, positions=[],
    ))
    return view


def get_market_candle_fetcher():
    return fetch_public_candles


def get_strategy_evaluator():
    return evaluate_xrp_long_breakout_outcome


def get_risk_evaluator():
    return evaluate_risk


async def serve_spa():
    return FileResponse(FRONTEND_DIR / "index.html")


async def health():
    return {"status": "ok", "application": "HapiCurrent", "mode": "development"}


async def market_products(quote: str = "USD"):
    quote_currency = quote.upper()
    if not validate_quote_currency(quote_currency):
        raise HTTPException(status_code=422, detail="Invalid quote currency")
    try:
        products = await fetch_public_products(quote_currency)
    except RuntimeError as error:
        raise HTTPException(status_code=502, detail=str(error)) from error
    return {
        "exchange": "coinbase",
        "quote_currency": quote_currency,
        "products": products,
    }


async def market_candles(
    symbol: str,
    timeframe: str = "1h",
    limit: int = Query(default=200, ge=1, le=300),
):
    product_id = symbol.upper()
    if not validate_product_id(product_id):
        raise HTTPException(status_code=422, detail="Invalid Coinbase product ID")
    if timeframe not in GRANULARITY_SECONDS:
        raise HTTPException(status_code=422, detail="Unsupported timeframe")
    try:
        candles = await fetch_public_candles(product_id, timeframe, limit)
    except RuntimeError as error:
        raise HTTPException(status_code=502, detail=str(error)) from error
    return {
        "exchange": "coinbase",
        "symbol": product_id,
        "timeframe": timeframe,
        "candles": candles,
    }


class InvestigationNote(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True, str_strip_whitespace=True)
    snapshot: str = Field(pattern='^[0-9a-f]{64}$')
    reason: str = Field(min_length=1, max_length=1000)


def paper_inventory(request: Request):
    return _inventory_response(request, None)


def preview_investigation(request: Request, note: InvestigationNote):
    return _inventory_response(request, note)


def _inventory_response(request: Request, note: InvestigationNote | None):
    """Local diagnostic only. No book selectors, filesystem arguments or write operations."""
    state = request.app.state
    headers = {'Cache-Control': 'no-store'}
    if request.query_params:
        raise HTTPException(400, 'Server selection only', headers=headers)
    if state.selected_book is None:
        if note is not None:
            raise HTTPException(409, 'No selection', headers=headers)
        return JSONResponse({'mode': 'paper', 'status': 'unselected'}, headers=headers)
    local = {'127.0.0.1', '::1'}
    if (state.inventory_review is not True or not request.client or request.client.host not in local
            or request.url.hostname not in local | {'localhost'}
            or any(k in request.headers for k in ('forwarded', 'x-forwarded-for', 'x-forwarded-host'))
            or request.headers.get('sec-fetch-site', 'same-origin') != 'same-origin'):
        raise HTTPException(403, 'Local review disabled', headers=headers)
    if request.headers.get('origin', str(request.base_url).rstrip('/')) != str(request.base_url).rstrip('/'):
        raise HTTPException(403, 'Local review only', headers=headers)
    store, selection = state.books, state.selected_book
    try:
        report = store.inventory_audit(*selection)
        snapshot = hashlib.sha256(
            state.review_epoch + json.dumps(asdict(report), sort_keys=True).encode()
        ).hexdigest()
        if note is not None:
            if snapshot != note.snapshot or not report.needs_review or report.gaps:
                raise HTTPException(409, 'Review unavailable or stale', headers=headers)
            try:
                draft = store.preview_reconciliation(
                    report, proposal='Investigate inventory discrepancy', reason=note.reason)
            except ValueError:
                raise HTTPException(409, 'Refresh evidence', headers=headers) from None
        if state.books is not store or state.selected_book != selection or state.inventory_review is not True:
            raise HTTPException(409, 'Selection changed', headers=headers)
    except (sqlite3.Error, OSError, ValueError, KeyError, TypeError, IndexError):
        raise HTTPException(503, 'Inventory evidence unavailable', headers=headers) from None
    if note is not None:
        return JSONResponse(draft.to_wire(), headers=headers)
    rows = []
    for row in report.rows:
        amounts = {name: str(getattr(row, name)) for name in (
            'free', 'held', 'tracked', 'unallocated', 'current_shortage', 'peak_shortage', 'overcommitted')}
        rows.append(dict(bot=row.bot, asset=row.asset, places=row.places, status=row.status,
                         candidates=row.candidates, intervals=[
                             [str(start), None if end is None else str(end)] for start, end in row.intervals
                         ], **amounts))
    return JSONResponse(dict(mode='paper', snapshot=snapshot, account=report.account, book=report.book,
                             status=report.status, needs_review=report.needs_review,
                             through_sequence=None if report.through_sequence is None else str(report.through_sequence),
                             legacy_orders=report.legacy_orders, gaps=report.gaps, rows=rows), headers=headers)


async def paper_portfolio(state: PaperPortfolioState = Depends(get_paper_portfolio_state)):
    if state is None:
        raise HTTPException(status_code=503, detail={"code": "portfolio_service_unavailable"})
    snapshot = state.get_snapshot()
    if snapshot is None:
        return {"mode": "paper", "status": "unconfigured", "snapshot": None}
    return {"mode": "paper", "status": "configured", "snapshot": snapshot.model_dump(mode="json")}


async def risk_evaluation(
    payload: RiskEvaluationRouteRequest,
    evaluator=Depends(get_risk_evaluator),
):
    if payload.evaluated_at.tzinfo is None or payload.evaluated_at.utcoffset() is None:
        raise HTTPException(status_code=422, detail={"code": "invalid_evaluation_time"})
    if evaluator is None:
        raise HTTPException(status_code=503, detail={"code": "risk_service_unavailable"})
    try:
        result = evaluator(
            payload.request, payload.policy, payload.context,
            evaluated_at=payload.evaluated_at,
        )
    except Exception as error:
        raise HTTPException(status_code=502, detail={"code": "risk_evaluation_failed"}) from error
    return result.model_dump(mode="json")


async def strategy_evaluation(
    payload: StrategyEvaluationRequest,
    candle_fetcher=Depends(get_market_candle_fetcher),
    evaluator=Depends(get_strategy_evaluator),
):
    strategy_id = payload.strategy_id
    symbol = payload.symbol.upper()
    if strategy_id != STRATEGY_ID:
        raise HTTPException(status_code=404, detail={"code": "strategy_unavailable"})
    if symbol != "XRP-USD" or not validate_product_id(symbol):
        raise HTTPException(status_code=422, detail={"code": "unsupported_product"})
    if payload.evaluated_at.tzinfo is None or payload.evaluated_at.utcoffset() is None:
        raise HTTPException(status_code=422, detail={"code": "invalid_evaluation_time"})
    if candle_fetcher is None or evaluator is None:
        raise HTTPException(status_code=503, detail={"code": "strategy_service_unavailable"})
    try:
        candles_5m, candles_1h, candles_4h = await asyncio.gather(
            candle_fetcher(symbol, "5m", 300),
            candle_fetcher(symbol, "1h", 200),
            candle_fetcher(symbol, "4h", 100),
        )
        candles_5m = [MarketCandle.model_validate(candle) for candle in candles_5m]
        candles_1h = [MarketCandle.model_validate(candle) for candle in candles_1h]
        candles_4h = [MarketCandle.model_validate(candle) for candle in candles_4h]
        evaluated_timestamp = payload.evaluated_at.timestamp()

        def closed_end_times(candles, interval_seconds):
            ends = []
            for candle in candles:
                end = candle.time + interval_seconds
                if end <= evaluated_timestamp:
                    ends.append(end)
            return ends

        closed_5m = closed_end_times(candles_5m, 300)
        closed_1h = closed_end_times(candles_1h, 3600)
        closed_4h = closed_end_times(candles_4h, 14400)
        data_as_of = (
            datetime.fromtimestamp(max(closed_5m), tz=timezone.utc)
            if closed_5m else None
        )
        # COR-02: each timeframe's latest expected closed candle is checked against the decision time.
        stale = stale_timeframes(
            candles_5m=candles_5m, candles_1h=candles_1h, candles_4h=candles_4h,
            evaluated_at=payload.evaluated_at, max_data_age_seconds=payload.max_data_age_seconds,
        )
        if not closed_5m:
            freshness = "incomplete"
        elif data_as_of and evaluated_timestamp - data_as_of.timestamp() > payload.max_data_age_seconds:
            freshness = "stale"
        elif stale:
            freshness = "stale"
        elif len(closed_5m) < 61 or len(closed_1h) < 25 or len(closed_4h) < 61:
            freshness = "incomplete"
        else:
            freshness = "current"
        outcome = None
        result = evaluator(
            symbol=symbol,
            candles_5m=candles_5m,
            candles_1h=candles_1h,
            candles_4h=candles_4h,
            evaluated_at=payload.evaluated_at,
            max_data_age_seconds=payload.max_data_age_seconds,
        )
        if isinstance(result, tuple):
            signal, outcome = result
        else:
            signal = result  # an injected signal-only evaluator
        if freshness in ("stale", "incomplete"):
            signal = None  # fail closed: never present a signal on stale or incomplete data
            outcome = freshness
    except RuntimeError as error:
        raise HTTPException(status_code=502, detail={"code": "market_data_unavailable", "message": str(error)}) from error
    except ValueError as error:
        raise HTTPException(status_code=422, detail={"code": "invalid_market_data", "message": str(error)}) from error
    return StrategyEvaluationResponse(
        strategy_id=strategy_id,
        symbol=symbol,
        status="signal" if signal is not None else "no_signal",
        freshness=freshness,
        data_as_of=data_as_of,
        evaluated_at=payload.evaluated_at,
        data_source="coinbase",
        signal=signal,
        outcome=outcome,
    )


async def websocket_endpoint(websocket: WebSocket):
    """Proxy one selected Coinbase ticker subscription to the browser client."""
    await websocket.accept()
    output = MarketEventQueue(maxsize=MAX_QUEUED_EVENTS)
    active: tuple[str, str, str, str] | None = None
    feed_task: asyncio.Task | None = None

    forward_task = asyncio.create_task(forward_market_events(websocket, output))
    try:
        while True:
            message = await websocket.receive_json()
            if not isinstance(message, dict):
                await websocket.send_json({
                    "type": "subscription.error",
                    "data": {"message": "Expected a JSON object subscription message."},
                })
                continue
            action = message.get("type")
            channel = message.get("channel")
            exchange = message.get("exchange")
            raw_symbol = message.get("symbol")
            timeframe = message.get("timeframe")
            symbol = raw_symbol.upper() if isinstance(raw_symbol, str) else ""
            valid = (
                isinstance(action, str) and action in {"subscribe", "unsubscribe"}
                and channel == "market.ticker"
                and exchange == "coinbase"
                and validate_product_id(symbol)
                and isinstance(timeframe, str) and timeframe in GRANULARITY_SECONDS
            )
            if not valid:
                await websocket.send_json({
                    "type": "subscription.error",
                    "data": {"message": "Expected market.ticker for a valid Coinbase product and supported timeframe."},
                })
                continue

            key = (channel, exchange, symbol, timeframe)
            if action == "subscribe":
                if active and active[2] != symbol and feed_task:
                    feed_task.cancel()
                    await asyncio.gather(feed_task, return_exceptions=True)
                    feed_task = None
                if active and active[2] != symbol:
                    while not output.empty():
                        try:
                            output.get_nowait()
                        except asyncio.QueueEmpty:
                            break
                active = key
                output.set_subscription(":".join(key))
                if feed_task is None:
                    feed_task = asyncio.create_task(stream_coinbase_ticker(symbol, output))
                subscribed = True
                feed_status = "connecting"
            else:
                if active == key:
                    if feed_task:
                        feed_task.cancel()
                        await asyncio.gather(feed_task, return_exceptions=True)
                        feed_task = None
                    active = None
                    output.set_subscription(None)
                    while not output.empty():
                        try:
                            output.get_nowait()
                        except asyncio.QueueEmpty:
                            break
                subscribed = False
                feed_status = "disconnected"

            await websocket.send_json({
                "type": "subscription.ack",
                "data": {
                    "action": action,
                    "channel": channel,
                    "exchange": exchange,
                    "symbol": symbol,
                    "timeframe": timeframe,
                    "subscribed": subscribed,
                    "feed_status": feed_status,
                },
            })
    except WebSocketDisconnect:
        pass
    finally:
        if feed_task:
            feed_task.cancel()
            await asyncio.gather(feed_task, return_exceptions=True)
        forward_task.cancel()
        await asyncio.gather(forward_task, return_exceptions=True)


def create_app(*, books: SQLiteBooks | None = None,
               selected_book: tuple[str, str] | None = None, inventory_review: bool = False) -> FastAPI:
    if selected_book is not None and books is None:
        raise ValueError("selecting a book requires a journal")
    application = FastAPI(title="HapiCurrent", version="0.1.0")
    application.state.paper_portfolio = PaperPortfolioState()
    application.state.inventory_review = inventory_review
    # Review snapshots expire on restart; this is not an authorization token.
    application.state.review_epoch = secrets.token_bytes(32)
    application.state.books = books
    application.state.selected_book = selected_book
    application.mount("/static", StaticFiles(directory=FRONTEND_DIR), name="static")
    application.get("/", include_in_schema=False)(serve_spa)
    application.get("/api/v1/health")(health)
    application.get("/api/v1/market/products")(market_products)
    application.get("/api/v1/market/{symbol}/candles")(market_candles)
    application.get("/api/v1/portfolio/paper")(paper_portfolio)
    application.get("/api/v1/inventory/paper")(paper_inventory)
    application.post("/api/v1/inventory/paper/preview")(preview_investigation)
    application.post("/api/v1/risk/evaluate")(risk_evaluation)
    application.post("/api/v1/strategy/evaluate", response_model=StrategyEvaluationResponse)(strategy_evaluation)
    application.websocket("/ws/v1")(websocket_endpoint)
    return application


app = create_app()


if __name__ == "__main__":
    uvicorn.run(
        "run:app",
        host="127.0.0.1",
        port=int(os.environ.get("HAPI_PORT", "8081")),
        reload=os.environ.get("HAPI_RELOAD", "1") == "1",
    )