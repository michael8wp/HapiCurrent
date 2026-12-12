# HapiCurrent Workspace Guide

This guide is an entry point for an agent or developer resuming work. For the task order and acceptance criteria, use `BUILD_PLAN_CURRENT.md`; for run/test instructions, see the README as well.

## What the app is today

HapiCurrent is a local FastAPI application serving a modular vanilla-JavaScript SPA. The active exchange path is public Coinbase market data. The app does **not** currently connect accounts, store credentials, submit orders, simulate paper fills, maintain a trade ledger, or run bots.

Implemented capabilities include:

- Product catalog and historical candle APIs for public Coinbase data.
- A WebSocket feed scoped to the selected product/timeframe, with heartbeat/feed status, bounded gap recovery, and explicit local queue-drop diagnostics.
- Request-time XRP-USD strategy evaluation and explicit-input pure risk evaluation APIs.
- An in-memory paper portfolio snapshot service and read-only GET endpoint. It begins unconfigured; no normal route creates or persists a snapshot.
- Overview/Analytics paper-status views, a one-shot strategy preview in Bots, a disabled Trading surface, and a Settings placeholder that does not request credentials.
- Markets pair/timeframe selection. Historical candles and live latest-trade ticker are different streams; ticker changes do not create/update candle bars.

## Start here when resuming

1. Read `AGENTS.md` and check `git status --short --branch` before edits.
2. Read `BUILD_PLAN_CURRENT.md` for the authoritative TODOs. The older `BUILD_PLAN.md` and `BUILD_PLAN_PH2.md` are design history, not reliable current-status lists.
3. Follow the actual implementation from `run.py`, then the relevant `backend/` service, frontend page, and `tests/`.
4. Preserve existing local/staged changes. Do not reset, commit, or push unless the owner asks.

## Active architecture map

- `run.py` — FastAPI composition root, API routes, WebSocket lifecycle, dependency seams, loopback Uvicorn entry point.
- `contracts.py` — Pydantic request/response and domain contracts.
- `backend/market_data.py` — Coinbase public catalog/candle normalization and bounded public trade history.
- `backend/market_stream.py` — public ticker/heartbeat handling, gap recovery, queue limits, feed diagnostics.
- `backend/strategy.py` — one deterministic, request-time XRP-USD signal candidate; no order/portfolio side effects.
- `backend/risk.py` — pure risk evaluation; it does not reserve funds or mutate paper state.
- `backend/paper_portfolio.py` — in-memory holder for explicitly supplied PAPER snapshots; not a ledger or executor.
- `frontend/js/core/router.js` and `frontend/js/app.js` — SPA navigation and shell.
- `frontend/js/pages/<page>/index.js` — isolated page modules for Overview, Markets, Trading, Bots, Analytics, and Settings. Keep page-owned resources within their mount/unmount lifecycle.
- `frontend/css/` — application, domain, and Markets styles.
- `tests/` — standard-library unittest coverage for route behavior, data normalization, stream recovery, domain services, and UI contract/source checks.
- `Archived/` — Git-ignored local reference only; not active runtime code.

## Current HTTP and WebSocket surface

- `GET /api/v1/health` — development health status.
- `GET /api/v1/market/products?quote=USD` — online public Coinbase products.
- `GET /api/v1/market/{symbol}/candles?timeframe=...&limit=...` — normalized public historical candles.
- `POST /api/v1/strategy/evaluate` — evaluates the registered supported XRP-USD candidate against public candle history; signal/no-signal only.
- `POST /api/v1/risk/evaluate` — side-effect-free evaluation requiring explicit request, policy, portfolio/venue context, and time.
- `GET /api/v1/portfolio/paper` — explicit unconfigured/configured paper snapshot; no authenticated balance lookup.
- `WS /ws/v1` — selected public `market.ticker` subscription; unsubscribe/disconnect cancels upstream work.

There are no account, credential, paper-intent/fill, bot lifecycle, order, execution-mode, transfer, or withdrawal endpoints. Tests enforce the current read-only/execution boundary.

## Local development and verification (Windows)

Use CPython 3.11 with `uv`. From the repository root, if the environment is not already installed:

```powershell
uv venv --python 3.11 .venv
uv pip install --python .venv/Scripts/python.exe -r requirements-test.txt
```

Start the app:

```powershell
.venv/Scripts/python.exe run.py
```

`HAPI_PORT` overrides the default port `8081`; `run.py` binds to `127.0.0.1`. Keep that loopback binding for private remote development and inspect current Tailscale Serve configuration rather than assuming an old tailnet address or listener is still valid.

Run checks from the project root:

```powershell
.venv/Scripts/python.exe -m unittest discover -s tests -v
.venv/Scripts/python.exe -m compileall -q run.py contracts.py backend tests
node --check frontend/js/pages/markets/index.js
```

The last recorded verification for the Markets sizing repair was 86 passing full-suite tests, 11 focused frontend tests, successful compile/syntax checks, and a fresh cache-disabled tailnet browser check that switched BTC-USD to ETH-USD and observed live ETH ticker events. Re-run checks after relevant changes; this is not a promise that the current worktree is clean.

## Git identity setup

The repository has been initialized on `main`, but at the last check it had no commit and no repository-local `user.name` or `user.email`. The initial files were staged and later edits are present in the working tree. Always inspect current status first.

Run `setup_git_identity.ps1` from PowerShell when ready to enter the author's own name/email. It configures identity for this repository only. It does not commit, stage, push, or alter global Git settings. Do not invent identity values.

## Next build milestone

The first substantial unbuilt slice is a local paper simulator: decide book creation/persistence and fill/fee/slippage semantics, then implement a ledger and `PaperExecutor`, paper-only API operations, and the Trading/Overview/Analytics integration. Bot lifecycle and connected-account/credential work have separate dependencies and owner/security decisions. The new plan keeps all live execution behind explicit approval.
