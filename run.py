from __future__ import annotations

import asyncio
import os
from datetime import datetime, timezone
from pathlib import Path

import uvicorn
from fastapi import Depends, FastAPI, HTTPException, Query, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse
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
from backend.risk import evaluate_risk
from backend.strategy import STRATEGY_ID, evaluate_xrp_long_breakout
from contracts import (
    RiskEvaluationRouteRequest,
    StrategyEvaluationRequest,
    StrategyEvaluationResponse,
    MarketCandle,
)

BASE_DIR = Path(__file__).resolve().parent
FRONTEND_DIR = BASE_DIR / "frontend"

app = FastAPI(title="HapiCurrent", version="0.1.0")
app.state.paper_portfolio = PaperPortfolioState()
app.mount("/static", StaticFiles(directory=FRONTEND_DIR), name="static")


def get_paper_portfolio_state() -> PaperPortfolioState:
    return app.state.paper_portfolio


def get_market_candle_fetcher():
    return fetch_public_candles


def get_strategy_evaluator():
    return evaluate_xrp_long_breakout


def get_risk_evaluator():
    return evaluate_risk


@app.get("/", include_in_schema=False)
async def serve_spa():
    return FileResponse(FRONTEND_DIR / "index.html")


@app.get("/api/v1/health")
async def health():
    return {"status": "ok", "application": "HapiCurrent", "mode": "development"}


@app.get("/api/v1/market/products")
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


@app.get("/api/v1/market/{symbol}/candles")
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


@app.get("/api/v1/portfolio/paper")
async def paper_portfolio(state: PaperPortfolioState = Depends(get_paper_portfolio_state)):
    if state is None:
        raise HTTPException(status_code=503, detail={"code": "portfolio_service_unavailable"})
    snapshot = state.get_snapshot()
    if snapshot is None:
        return {"mode": "paper", "status": "unconfigured", "snapshot": None}
    return {"mode": "paper", "status": "configured", "snapshot": snapshot.model_dump(mode="json")}


@app.post("/api/v1/risk/evaluate")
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


@app.post("/api/v1/strategy/evaluate", response_model=StrategyEvaluationResponse)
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
        if data_as_of and evaluated_timestamp - data_as_of.timestamp() > payload.max_data_age_seconds:
            freshness = "stale"
        elif len(closed_5m) < 61 or len(closed_1h) < 25 or len(closed_4h) < 61:
            freshness = "incomplete"
        else:
            freshness = "current"
        signal = evaluator(
            symbol=symbol,
            candles_5m=candles_5m,
            candles_1h=candles_1h,
            candles_4h=candles_4h,
            evaluated_at=payload.evaluated_at,
            max_data_age_seconds=payload.max_data_age_seconds,
        )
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
    )


@app.websocket("/ws/v1")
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


if __name__ == "__main__":
    uvicorn.run(
        "run:app",
        host="127.0.0.1",
        port=int(os.environ.get("HAPI_PORT", "8081")),
        reload=os.environ.get("HAPI_RELOAD", "1") == "1",
    )

