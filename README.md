# HapiCurrent

> **Time contract for new development — required; signed i64 floor microseconds plus a nanosecond remainder for precision-sensitive evidence.** Persist domain instants as signed 64-bit Unix microseconds (UTC), with `_us` field names and decimal strings in JSON. Inject clocks, measure elapsed time with a monotonic clock, and order events by sequence, not timestamp. Existing v1 candles stay in seconds; existing date-time fields keep their wire formats. See [Time and ordering](SDK_Interfaces.md#time-and-ordering).

HapiCurrent is an early-stage, modular crypto-trading project focused on XRP. **Paper trading is the main mode.** It has a local FastAPI-served browser app for market exploration, a Python paper-trading backend (books, journals, orders, admission, holds, lots, fills and risk), a backtest runner, and strategy plugins. Trading, account data, and bot control are not connected to the page.

## Repository layout

- `run.py`, `run.bat`: the local development server and its Windows launcher.
- `contracts.py`: typed data-only domain contracts.
- `backend/`: paper books and journals (`sqlite_books.py`, `paper_books.py`, `paper_journal.py`), orders and admission (`orders.py`, `order_engine.py`, `admission.py`), holds, lots and performance, market data and evidence, fill model, risk, XRPL asset keys, amounts and issuer lookup, and the backtest runner (`backtest_runner.py`).
- `strategies/`: strategy plugins, each with a written `*_spec.md` describing its rules.
- `baselines/`: scripts that run plugins and the earlier Donchian control through the backtest runner and write sweep or first-run outputs.
- `frontend/`: the vanilla JavaScript ES-module SPA.
- `tests/`: the standard-library test suite and fixtures.
- `Archived/`: legacy scaffolding kept locally for historical reference only. It is not tracked in git, not imported by the active app, and not verified as functional or safe to execute.

## Strategy plugins and backtest runner

The engine owns risk, sizing and execution. A plugin only evaluates signals from closed candles: it declares a manifest, and the runner calls `evaluate_entry` at each decision point and `evaluate_exit` while a position is open. Plugins keep no state between calls and do no I/O.

- `strategies/strategy001.py`: freqtrade Strategy001, EMA20/50 cross with Heikin-Ashi confirmation, long only. See `strategy001_spec.md`.
- `strategies/turtle_s1.py`: Turtle System 1, 20-candle Donchian breakout, long only. See `turtle_s1_spec.md`.
- `strategies/rsi2_pullback.py`: Connors RSI(2) pullback, long only. See `rsi2_pullback_spec.md`.

Current plugin contract features in `backend/backtest_runner.py`:

- `contract_version` (currently 1; a manifest without it is read as 1).
- Data feeds identified by feed keys (`symbol`, `timeframe`, `kind`), with `market.symbols` as the manifest's symbol rule.
- Signal `kind`: `entry` is supported; `target_position` is reserved for later.
- `reentry.scaling`: a scaling plan schema that is validated but not executed yet, because the runner trades single entries only.
- Deterministic signal IDs.

The runner steps on closes of the primary timeframe with no lookahead, fills entries at the next primary candle open by default, applies fees per side, and checks exits in a deterministic priority order.

Generate baseline and sweep outputs from the project root, for example:

```powershell
.venv\Scripts\python.exe baselines\build_turtle_s1_sweep.py
```

The pre-removal Donchian control baseline is tracked. Newer generated JSON/CSV outputs are intentionally untracked and can be regenerated with the `baselines/build_*.py` scripts.

**Planned plugin runtime:** plugins as WebAssembly components against a versioned WIT world (`hapicurrent:strategy@0.1.0`, mapping to `contract_version` 1), written in Python or Rust. Until then, Python plugins run natively in the lab through the backtest runner.

## How the active app works

- The SPA presents each section as an isolated JavaScript module with a mount/unmount lifecycle.
- FastAPI serves the page, health endpoint, read-only Coinbase product catalog, market-history endpoint, and WebSocket subscription contract from one local development server.
- The Markets pair selector is populated from Coinbase Exchange's public `/products` catalog, filtered to online USD products; product IDs and display fields are validated and normalized server-side.
- The market-history endpoint serves public data only. This boundary lets the UI evolve without putting exchange credentials or authoritative trading state in the browser.

## Versioning and compatibility

During development, Git commits identify the application and its internal modules as a unit. Keep module interfaces explicit and tested. Introduce separate module versions only when components ship independently.

- Keep the existing HTTP (`/api/v1`) and WebSocket (`/ws/v1`) contracts stable. Introduce a new API version for breaking changes.
- Opening a configured v1 paper journal upgrades it transactionally to schema v2. Back up the database before upgrading; older binaries cannot read v2. Old remainders remain unknown. No configured journal is opened by default.
- For reproducible simulated fills, record the fill model, configuration, input evidence and exact implementation revision. A Git commit identifies a clean build; mark modified builds separately.

## Current status

The default server provides public Coinbase data, strategy and risk evaluation, and an unconfigured paper portfolio (`GET /api/v1/portfolio/paper`). It does not run bots, connect accounts, store credentials or place orders.

**Local paper inventory review.** Overview reads `GET /api/v1/inventory/paper` separately from the opening snapshot. For a trusted, isolated development process use `create_app(books=store, selected_book=(account_id, book_id), inventory_review=True)` with an existing `SQLiteBooks` store. Bind directly to `127.0.0.1`, without a proxy or sharing service. Local checks are not authentication. The default instance has no selected book. Selection is server-side only. This uncached, manual-refresh view covers linked positions, not a complete wallet valuation. Quantities are signed atomic-unit strings with `places`; sequence numbers are strings. A warning does not authorize any action. No signing, repair or submission endpoint is provided.

Review, Overview and Bots open the same whole-book investigation. `POST /api/v1/inventory/paper/preview` evaluates a snapshot digest and a reason (1–1000 characters) without posting a decision. Only the server supplies the fixed investigation proposal and simulated reviewer. Recheck the evidence after changes. The draft is temporary, not an override; the preparation time and statement hash can differ between previews. A snapshot belongs to one running app instance. After restart, a stale response or access denial, refresh before reviewing again. Hiding the tab discards any draft.

**Review Help.** Open `#/help` to search bundled articles, or use 🛈 and Learn more without leaving an investigation. No external help service is required. Technical details are expandable. Long journal histories are paged in the browser, not on the server. Run `node --test tests/review_help.test.mjs` with Node 24 to verify topic links.

`backend.sqlite_books.SQLiteBooks(data_root, clock, asset_scales)` stores paper books in `paper-books.sqlite3` under a caller-selected private directory outside the installation. `run.create_app(books=store, selected_book=(account_id, book_id))` enables the existing portfolio GET for that book only. No HTTP write route is installed. Keep configured instances private; selection is not authentication.

The backend library also includes the paper order executor, order admission, holds, lots and performance, archives, market evidence, the fill model, and XRPL asset support. These are exercised by tests rather than by the browser app.

The risk engine owns `backend.risk.StopPolicy` (default loss distance: 10 percentage points of entry price). For plugin BUY sizing pass `plugin_exits=manifest["exits"]` to `evaluate_risk`. Explicit prices take precedence; an unresolved declared stop or a manual preview without a stop still needs input. The plugin cannot configure the fallback.

To compare with source rules, pass `apply_risk_stop=True` to `run_backtest`. Both paths accept the same `stop_policy` object; sizing uses the reference price and simulation uses the fill. The runner records the configured percentage in PnL assumptions. Source-only runs remain the default and signal-only controls stay signal-only. This is not a live protective order.

Next steps include multi-fill positions for scaling in, per-venue maker/taker fees and the WIT/WebAssembly plugin runtime.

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

477 tests pass as of 2026-12-17. The suite covers the SPA shell, health and scoped ticker WebSocket behavior, Coinbase ticker normalization/forwarding, heartbeat and sequence-gap handling, stale-feed reconnects, bounded public trade recovery and retry backoff, candle normalization/aggregation, public product-catalog filtering/validation, timeframe and product validation, paper books, journals, portfolio state, orders, admission, holds, lots, performance and archives, fill simulation, market evidence and streams, Decimal risk sizing/policy boundaries, XRPL assets and issuer lookup, the backtest runner, the three strategy plugins, signal age and signal IDs, and route behavior. `requirements.txt` declares runtime dependencies; `requirements-test.txt` adds the TestClient dependency required for the full suite. No lock-file workflow is currently adopted.
