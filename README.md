# HapiCurrent

> **Time contract for new development — required; signed i64 floor microseconds plus a nanosecond remainder for precision-sensitive evidence.** Persist domain instants as signed 64-bit Unix microseconds (UTC), with `_us` field names and decimal strings in JSON. Inject clocks, measure elapsed time with a monotonic clock, and order events by sequence, not timestamp. Existing v1 candles stay in seconds; existing date-time fields keep their wire formats. See [Time and ordering](SDK_Interfaces.md#time-and-ordering).

HapiCurrent is an early-stage, modular crypto-trading project. Its current browser application is a local FastAPI-served SPA for market exploration. Trading, account data, and bot control are not connected to the page.

## Archived legacy modules

Legacy adapter, data-abstraction, portfolio-state, strategy, risk, and SDK-interface scaffolding is now preserved under [`Archived/`](Archived/README.md) for historical reference only. The old architecture drafts and prototype strategy-cycle notes are archived there as well. These files are not imported by the active app and are not verified as functional or safe to execute.

## How the active app works

- The SPA presents each section as an isolated JavaScript module with a mount/unmount lifecycle.
- FastAPI serves the page, health endpoint, read-only Coinbase product catalog, market-history endpoint, and WebSocket subscription contract from one local development server.
- The Markets pair selector is populated from Coinbase Exchange's public `/products` catalog, filtered to online USD products; product IDs and display fields are validated and normalized server-side.
- The market-history endpoint serves public data only; it does not invoke archived strategy, risk, state, or execution prototypes. The typed data-only domain contracts live in `contracts.py`.
- This boundary lets the UI evolve without putting exchange credentials or authoritative trading state in the browser.

## Versioning and compatibility

During development, Git commits identify the application and its internal modules as a unit. Keep module interfaces explicit and tested. Introduce separate module versions only when components ship independently.

- Keep the existing HTTP (`/api/v1`) and WebSocket (`/ws/v1`) contracts stable. Introduce a new API version for breaking changes.
- Opening a configured v1 paper journal upgrades it transactionally to schema v2. Back up the database before upgrading; older binaries cannot read v2. Old remainders remain unknown. No configured journal is opened by default.
- For reproducible simulated fills, record the fill model, configuration, input evidence and exact implementation revision. A Git commit identifies a clean build; mark modified builds separately.

## Current app status

The default server provides public Coinbase data, strategy and risk evaluation, and an unconfigured paper portfolio. It does not simulate fills, run bots, connect accounts, store credentials or place orders.

`backend.sqlite_books.SQLiteBooks(data_root, clock, asset_scales)` stores paper openings in `paper-books.sqlite3` under a caller-selected private directory outside the installation. `run.create_app(books=store, selected_book=(account_id, book_id))` enables the existing portfolio GET for that book only. No HTTP write route is installed. This is an opening journal, not a trading ledger. Keep configured instances private; selection is not authentication.

## Browser application shell (development)

The current browser shell is a vanilla JavaScript ES-module SPA served by FastAPI. It has hash-routed views for Overview, Markets, Trading, Bots, Analytics, and Settings; page modules use `render`/`mount`/`unmount` so view-specific resources can be cleaned up. The Markets view gets its pair selector from `GET /api/v1/market/products?quote=USD`, which returns Coinbase Exchange products with `status=online`; it defaults to BTC-USD when available and otherwise selects the first listed pair. It loads TradingView Lightweight Charts and retrieves up to 200 public historical candles for the selected pair and timeframe from `GET /api/v1/market/{symbol}/candles`. Supported intervals are `1m`, `5m`, `15m`, `1h`, `4h`, and `1d`; the 4h view is aggregated from Coinbase's hourly candles and may return fewer bars due to the provider's upstream cap.

The versioned health endpoint is `GET /api/v1/health`; the WebSocket endpoint is `/ws/v1`. It accepts one scoped `market.ticker` subscription at a time (`exchange: coinbase`, a validated product ID, and a supported timeframe), proxies Coinbase's public `ticker` and `heartbeat` channels, and cancels the upstream task on unsubscribe or browser disconnect. Feed status events distinguish connecting, live, stale, recovering, reconnecting, and error states. On a verified trade-ID gap the server emits `market.trades_recovered` with the contiguous backfill; the browser applies those trades to the live last-price strip. The live ticker carries the latest price and trade size; chart bars remain historical and do not update or aggregate live trades. Provider outages can interrupt updates; unrecoverable gaps are explicitly reported as incomplete. Balances, orders, bot actions, and live trading controls are not implemented; this market feed is read-only and requires no credentials.

## Development setup (Windows)

Use CPython 3.11 with [uv](https://docs.astral.sh/uv/). From the project root, create an isolated environment and install the runtime plus test dependencies:

```powershell
uv venv --python 3.11 .venv
uv pip install --python .venv/Scripts/python.exe -r requirements-test.txt
```

Start the local app with:

```powershell
.venv/Scripts/python.exe run.py
```

The default development port is `8081` (`HAPI_PORT` overrides it). The server binds to `127.0.0.1` only. `run.bat` remains available as a convenience launcher when `.venv` exists.

## Offline exchange contracts

`backend/exchange_evidence.py` normalizes selected Coinbase Advanced Trade and Kraken Spot fixtures without credentials or network calls. It does not replace the active Coinbase Exchange feed or authorize account actions. See [exchange evidence](SDK_Interfaces.md#offline-exchange-evidence).

## Tests

The cross-language time tests require Node.js on PATH (tested with Node 24.19.0). Shared signed i64 fixtures live in `tests/fixtures/time_us.json`.

Run the standard-library suite from the project root using the isolated interpreter:

```powershell
.venv/Scripts/python.exe -m unittest discover -s tests -v
```

It covers the SPA shell, health and scoped ticker WebSocket behavior, Coinbase ticker normalization/forwarding, heartbeat and sequence-gap handling, stale-feed reconnects, bounded public trade recovery and retry backoff, candle normalization/aggregation, public product-catalog filtering/validation, timeframe and product validation, paper portfolio state, deterministic XRP breakout signal/no-signal and closed-candle gates, Decimal risk sizing/policy boundaries, and route behavior. `requirements.txt` declares runtime dependencies; `requirements-test.txt` adds the TestClient dependency required for the full suite. No lock-file workflow is currently adopted.
