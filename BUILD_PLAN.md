# HapiCurrent Remaining Build — Functional Design and Agent Plan

**Status:** Historical working build contract; current status and sequencing are superseded by [BUILD_PLAN_CURRENT.md](BUILD_PLAN_CURRENT.md). Keep this file as a reference for its original scope, safety decisions, and acceptance notes.

**Scope:** Read-only market data, deterministic strategy/risk evaluation, and paper-only state.
**Not approval for:** Authentication, exchange credentials, order submission, fund movement, or live trading.

**End-state direction:** HapiCurrent is intended to eventually support user-directed and bot-directed live trades behind an explicit paper/live mode control. That future direction does not authorize live execution in the early milestones; live capability is a later, separately gated phase below.

## Design assumptions

1. HapiCurrent remains a local, single-user development app until a separate authentication/security design is approved.
2. The existing public Coinbase Exchange catalog, candle, ticker, and trade-recovery paths are the only market-data provider in the first functional milestone. They remain credential-free and read-only.
3. Strategy and risk results may be previewed; portfolio state and any simulated fills must be explicitly paper state. No API route in this plan may call an exchange write endpoint.
4. No strategy has been shown to be a reliable edge. The owner authorized selecting an evidence-backed candidate for deterministic paper-preview evaluation; it remains an unvalidated research hypothesis. The proposed XRP-USD spot/long-only v1 risk policy uses 3% equity risk, 25% per-position and 50% total exposure, max 1 position per strategy/2 per account, no adds, 5-second quote freshness, 0.40% fees each side, 0.05% entry slippage, 0.10% stop slippage, and a 3x estimated-cost stop floor. These are proposed test inputs, not proven-optimal values or hidden production defaults; pass them explicitly. Account equity is USD cash plus holdings marked at current bid, excluding cold storage.
5. `Archived/ARCHITECTURE.md` is historical and aspirational; `SDK_Interfaces.md` is now reconciled to tested contracts. If either conflicts with runtime behavior, runtime code and tests describe what works today.
6. This document is the ordered TODO source for remaining functional scope. Update its checkboxes and acceptance evidence when tasks are completed. Keep `README.md` as the concise user-facing status page.
7. Strategy candidate evaluation and future paper-run monitoring belong in **Bots**; **Trading** is reserved for a later, separately gated execution surface. The current strategy API only evaluates public Coinbase candle history and returns a signal/no-signal result. It does not simulate paper fills, run continuously against a live stream, or persist paper trade results. Do not present the preview as completed paper trading; define and implement those capabilities as a separate paper-bot milestone before any live-trading phase.

## Current verified baseline

- `run.py` serves the vanilla-JS SPA and FastAPI API on localhost. Existing routes cover health, public Coinbase products, historical candles, and a scoped ticker WebSocket.
- `backend/market_data.py` and `backend/market_stream.py` implement public Coinbase data normalization, bounded gap recovery, and feed status reporting. Current route and stream coverage is in `tests/`.
- The Markets page uses those public APIs. Trading, Bots, Analytics, and Settings are not connected to strategy, risk, portfolio, account, or bot services.
- `Archived/main.py`, `Archived/Data/DataAbstractionLayer.py`, `Archived/Strategy/StrategyEngine.py`, `Archived/Risk/RiskManager.py`, `Archived/State/BookState.py`, `Archived/Adapters/CoinbaseAdapter.py`, and `Archived/SDK_Interfaces.py` are retained for historical reference only, outside the active web-service path. Canonical validated domain contracts live in `contracts.py`.
- The archived `RiskManager.calculate_size` used a simulated ATR and a hard-coded quantity cap; it is not suitable for real risk decisions. Archived `AbstractBookState` has unimplemented state methods and a superficial paper-success helper. `StrategyEngine` loads a no-op stub rather than a real strategy.
- `Archived/Adapters/CoinbaseAdapter.py` contains an authenticated order-submission method, hard-coded/fake data, and an import of `coinbase_advanced_trade_v2` that is absent from `requirements.txt`. It is not wired into `run.py` and is retained only for historical reference. Do not connect or install this adapter as part of the read-only/paper milestones.
- `backend/market_stream.py` imports `websockets` directly, while `contracts.py` imports Pydantic v2 directly. `requirements.txt` declares `websockets>=10.4,<16` and `pydantic>=2.7,<3` in addition to FastAPI and Uvicorn; the current development environment reported websockets 15.0.1 and Pydantic 2.14.1. The manifest still needs a clean-environment installation check.

## Safety invariants

For Milestones 0–3, every task and pull request must preserve all of these. The later live-execution phase must satisfy its additional approval and safety gates before any live executor can be enabled:

- No browser-delivered API keys, secrets, signing keys, or credentials.
- No live orders, withdrawals, transfers, or authenticated exchange calls.
- No live account balance represented as paper balance, and no mock/fabricated market or account data shown as real.
- Missing, stale, incomplete, or invalid market data must be explicit; never silently use cached or placeholder values as current.
- Paper mode must be enforced server-side. A UI label alone is not a safety control.
- Keep existing public-market-data routes independent from paper portfolio state.
- Do not add a `LIVE` toggle, order endpoint, credential form, or live-mode configuration path in this scope.

## Target service boundary

Keep `run.py` as the FastAPI composition root for the current app. Integrate domain services through injected, typed interfaces instead of importing module internals directly into route handlers. Reuse the existing public market-data service for public candles/tickers; do not route through `Archived/Adapters/CoinbaseAdapter.py`.

### Proposed versioned API contracts

The paths below are the proposed contract for the first integration. If implementation discovers a concrete incompatibility, update this section and its tests in the same change; do not silently create a different contract.

- `POST /api/v1/strategy/evaluate`
  - Accepts an explicit `strategy_id`, validated product ID, and supported timeframe/history request. No implicit default strategy.
  - Uses public market data and a registered deterministic strategy implementation.
  - Returns the strategy ID, symbol, timeframe, evaluation/data freshness metadata, and zero or more typed signals. A missing/unregistered strategy is a typed error, not a successful empty result.
  - Does not submit, queue, or execute an intent.
- `POST /api/v1/risk/evaluate`
  - Accepts a typed candidate plus the explicitly configured paper-risk inputs needed to evaluate it (entry, stop/risk distance, paper equity/limits, and quantity where applicable).
  - Returns `approved`/`rejected`, normalized size when calculable, and machine-readable reason codes. Missing required inputs are validation errors; no simulated ATR, arbitrary equity, or silent quantity default.
  - Must be deterministic and side-effect free. It must not change portfolio state.
- `GET /api/v1/portfolio/paper`
  - Returns only the local paper ledger, with explicit `mode: "paper"`, currency/asset quantities, valuation timestamp/source, and any available realized/unrealized PnL fields. If valuation data is unavailable or stale, say so rather than inventing a value.
  - Does not query authenticated accounts or exchange balances.

Use Pydantic request/response models at the HTTP boundary, explicit validation, and consistent error bodies. FastAPI's default validation behavior may be retained if tests document it; domain/provider failures must not be returned as successful empty data. Keep response fields JSON-safe and versioned under `/api/v1`.

**Not in the first API contract:** paper fill submission, order history, bot start/stop, user accounts, credential management, live portfolio state, or exchange execution. A paper-fill route is a separate design decision after the ledger and risk checks are tested.

## Ordered agent TODOs

Work top-to-bottom. An item is complete only when its acceptance checks pass and its evidence is recorded in the PR or this file. Do not mark a blocked product decision complete by substituting a stub.

For the detailed paper-first integration and eventual user/bot live-trading architecture, see [BUILD_PLAN_PH2.md](BUILD_PLAN_PH2.md). It expands this sequence; it does not grant approval to enable live execution.

### Milestone 0 — Contract and environment hygiene

- [x] **M0-1 — Declare the active WebSocket dependency.** `requirements.txt` now includes `websockets>=10.4,<16`, matching the direct import in `backend/market_stream.py` and the installed/tested 15.0.1 line. **Clean-environment acceptance:** covered with M0-4 using `requirements-test.txt` (which includes `requirements.txt`), app startup, and full-suite results recorded under M0-4.
- [x] **M0-2 — Reconcile domain schemas.** Compared active normalized payloads and existing schemas; added Pydantic v2 JSON-safe product, ticker-event, candle-series, strategy-signal, risk-request/result, and paper-portfolio models in `contracts.py`; canonicalized `side`, `entry_price`, and explicit base/quote units. **Evidence:** eight tests in `tests/test_domain_schemas.py` cover normalized active payloads, JSON round-trips, invalid OHLC, legacy aliases, and PAPER-only mode; `python -m unittest discover -s tests -v` passed (38 tests). Domain APIs remain unwired; M0-2 adds schemas only.
- [x] **M0-3 — Fence off unsafe legacy adapter behavior.** Moved all disconnected legacy source modules and historical design notes under root `Archived/`; extracted canonical schemas to `contracts.py`; left the active `run.py`/`backend` path without imports of archived modules. **Evidence:** `tests/test_legacy_archive.py` checks archived paths, active imports, GET-only API routes, and absence of account/execution/order/transfer route paths; no legacy SDK was installed.
- [x] **M0-4 — Establish one test/install command.** Documented CPython 3.11 with `uv`, the isolated install command, app start command, and full standard-library test command in `README.md`. `requirements.txt` declares runtime dependencies; `requirements-test.txt` includes it and adds the dependency needed by FastAPI/Starlette's test client. No lock-file workflow is adopted. **Evidence:** a fresh `.venv` on CPython 3.11.16 installed from `requirements-test.txt` (22 packages); `run.py` served the health response and SPA shell successfully on an isolated loopback port and the temporary server was stopped; `.venv/Scripts/python.exe -m unittest discover -s tests -v` passed (41 tests). The first clean-suite attempt exposed the undeclared TestClient backend; adding it to `requirements-test.txt` made the documented fresh-environment workflow pass.

### Milestone 1 — Safe domain services (paper/read-only)

- [x] **M1-1 — Implement paper portfolio state.** Replaced the archived abstract/no-op state behavior with `backend.paper_portfolio.PaperPortfolioState`, an in-memory service that starts empty and only accepts complete, validated PAPER snapshots. Initial balances must be supplied explicitly; updates replace snapshots and do not simulate fills. **Evidence:** five unit tests cover empty state, deterministic replacement, rejection of invalid/live snapshots without state mutation, isolation between independent service instances, and JSON round-trip. No DB, exchange credentials, or API routes were added. The active app has dependency seams for M1-4 routes; portfolio state remains an in-memory singleton on the module-level FastAPI app, so app-instance isolation/factory wiring remains future work if multiple app instances are needed.
- [x] **M1-2 — Implement risk evaluation as a pure function.** Added `backend/risk.py` and explicit Decimal risk inputs in `contracts.py`. BUY sizing requires an explicit stop below the entry reference, uses the proposed 3% equity budget, fee/slippage-adjusted loss per unit, 3x cost floor, 25% position/50% total exposure caps, cash cap, requested-size cap, and venue-step rounding. The supplied cost rates are 0.40% per-side fees, 0.05% entry slippage, and 0.10% stop slippage. Test prices `$1.00` entry/`$0.90` stop are assumed fixtures only, not user-provided market defaults. XRP-USD allowlisting, 5-second quote freshness, no-add/position-count checks, and SELL-only unreserved holdings are enforced. The test policy is explicit input, not a proven-optimal production default; daily loss/drawdown remain disabled. Evaluation is deterministic and does not reserve funds, mutate portfolio state, or log account telemetry. Atomic reservations, duplicate-ID rejection, and equity/realized-unrealized-PnL/peak logging are deferred to the stateful paper ledger/execution milestone. **Evidence:** 14 focused risk tests pass; full `.venv/Scripts/python.exe -m unittest discover -s tests -v` passes (60 tests); `compileall -q run.py contracts.py backend tests` succeeds; `uv pip check --python .venv/Scripts/python.exe` reports all 22 packages compatible. Decimal quantities serialize as JSON strings to retain precision.
- [x] **M1-3 — Select and implement the first real strategy.** Selected `xrp-donchian48-er24-long-v1`, a signal-only paper-preview adaptation of Imhotep's IMH-98/IMH-94 long-only XRP-USD breakout research. It uses the IMH-34 5m Donchian N=48 close-cross, 5m ATR14 band `[0.30%, 9.0%)`, strict completed-4h up-regime (close > seeded EMA50 and MACD(12,26) > signal EMA9), and completed-1h ER24 >= 0.30. Its source backtests showed positive OLD/OOS results for long candidates, but IS was only 1 trade for the cited N=48 variant and no forward validation was recorded; returns are research-specific per-100-XRP outputs, not a validated spot edge. HapiCurrent implementation is `backend/strategy.py`, a pure function returning `StrategySignal` or `None`; it consumes only closed, aligned, contiguous candles, requires explicit `evaluated_at` and `max_data_age_seconds`, and has no execution/portfolio side effects. The research configuration used a 2% stop, 2.5% target and 360-minute maximum hold; these are documented candidate parameters, not applied by the evaluator or approved production risk defaults. **Evidence:** eight focused strategy tests cover signal, no-signal, stale/insufficient data, strict 4h and ER gates, unsupported product and gapped input; the full documented `.venv/Scripts/python.exe -m unittest discover -s tests -v` suite passes (68 tests), `compileall` succeeds, and `uv pip check` reports 22 compatible packages. Route integration remains M1-4.
- [x] **M1-4 — Integrate one API route per domain service.** Added `POST /api/v1/strategy/evaluate`, `POST /api/v1/risk/evaluate`, and `GET /api/v1/portfolio/paper` with typed request/response contracts and FastAPI dependency seams for the candle fetcher, evaluators, and paper state. Strategy evaluation is limited to the registered XRP-USD candidate and requests 300 5m, 200 1h, and 100 4h bars; returns explicit `signal`/`no_signal`, source, and evaluation time; missing dependencies return 503, unsupported strategies 404, invalid data 422, and provider failures 502. Risk requires the complete explicit request, policy, and account/venue context, returns the deterministic pure evaluator result, and does not mutate state. Portfolio returns only explicit paper state, or a 200 `unconfigured` empty status without inventing balances. The existing market routes are unchanged. **Evidence:** route tests cover valid and invalid requests, unknown strategy, missing service, provider failure, no-signal response, explicit unconfigured/configured portfolio, and risk result; active API boundary tests permit only these evaluation POSTs and no order/account/execution routes. `.venv/Scripts/python.exe -m unittest discover -s tests -v` passes (76 tests). No live provider smoke or UI integration was performed; M1-5 remains open.
- [x] **M1-5 — Connect the browser to read-only/paper results.** Overview and Analytics consume `GET /api/v1/portfolio/paper`; configured values are labelled paper, while unconfigured state is explicit and never seeded. Bots hosts the signal-only strategy preview from `POST /api/v1/strategy/evaluate`, with Coinbase provenance, evaluation/data timestamps, and current/stale/incomplete/error states. Trading remains an informational, disabled execution surface. The strategy API does not run continuously against the ticker, simulate paper fills, or persist trade results; the UI states this limitation. Analytics keeps performance blank without verified history and explains that risk needs explicit inputs. No order, fill, start/stop, or assumed account controls/values were added. Each API request is aborted on page unmount. **Evidence:** `.venv/Scripts/python.exe -m unittest discover -s tests -v` passes (83 tests); JS `node --check` and Python `compileall` pass. Browser confirmed Bots receives a current Coinbase strategy response, Trading has no strategy preview or controls, paper portfolio is explicitly unconfigured, and no console errors or horizontal overflow occur at 375px and 1440px. Existing Markets behavior was verified on Coinbase: 393 USD products, 200 BTC-USD 1m candles, live scoped ticker, no console errors. Portfolio timestamp is shown without inventing a staleness threshold; strategy freshness is explicit.
- [x] **M1-6 — Surface local market-event queue loss.** Keep the Coinbase event queue bounded and preserve its latest-event behavior, but count any evicted event and forward a `market.feed_status` degraded notice with the selected subscription, product, event type, and available trade/sequence identifiers. The Markets view keeps the local-loss warning visible until selection changes. This is an in-process delivery diagnostic, not Coinbase gap recovery; it does not replay or claim recovery of the evicted event. **Evidence:** a focused async test forces overflow and verifies the event delivered to the browser-facing forwarder includes the lost BTC-USD trade ID/sequence and subscription key; the full suite passes (84 tests). Browser check verifies normal feed behavior and current UI source; no real overload was induced in the provider smoke.

### Milestone 2 — Authentication and bot services (separate approval required)

- [ ] **M2-1 — Write an authentication/security decision record before implementation.** Decide identity provider/session model, local vs hosted threat model, server-side secret storage, authorization matrix, CSRF/CORS policy, audit/log redaction, and account isolation. **Blocked until approved.**
- [ ] **M2-2 — Design bot lifecycle, paper-strategy testing, and idempotency.** Define bot ownership, allowed states, start/stop semantics, request idempotency, persistence/restart recovery, and risk-check integration. Specify how strategies consume live public-market updates while simulated positions/fills remain strictly PAPER: signal-to-order rules, fill/partial-fill behavior, fee/slippage inputs, balance accounting, stop/exit lifecycle, and stale/gap handling. No paper-run control may imply an exchange order. Do not add bot controls before these contracts exist. **Accept when:** the paper-run contract is testable and approved, with no implicit fee/fill/account defaults. **Blocked on M2-1 and product decisions.**
- [ ] **M2-3 — Implement protected routes and isolation tests.** Cover unauthenticated requests, cross-user access, duplicate requests, and risk rejection. Never store or return raw credentials. **Accept when:** every protected route has authorization tests and credential exposure checks.

### Milestone 3 — Additional read-only providers

- [ ] **M3-1 — Choose one provider at a time.** For each provider, record public endpoints, supported symbols/timeframes, rate limits, data freshness, reconnect/heartbeat behavior, gap-recovery bounds, credential requirements, and licensing constraints before implementation.
- [ ] **M3-2 — Implement its normalized read-only adapter and contract tests.** Do not add trading or fund movement. **Accept when:** shared catalog/history/ticker contract tests pass, provider errors are explicit, and a bounded read-only smoke test identifies the provider and product.
- [ ] **M3-3 — Verify provider selection in the UI/API.** Ensure returned data includes source metadata and clear stale/error handling; never merge sources without explicit ordering and timestamp rules.

### Milestone 4 — Explicit paper/live mode and guarded live trading

This milestone is the eventual live-trade feature path, not part of the early read-only/paper build. It is blocked until the owner approves the threat model, mode scope, risk policy, credential custody, and first exchange. New contexts must start in PAPER; the server, not the browser, resolves effective mode.

- [ ] **M4-1 — Approve live-trading policy and threat model.** Define who may enable LIVE, whether mode is per user and per bot, confirmation/re-authentication, allowed order types/products, risk limits, key permissions/storage, audit, reconciliation, kill switch, and incident response. **Blocked until explicit owner approval.**
- [ ] **M4-2 — Implement server-enforced mode policy and toggle.** Expose mode only for authorized contexts; version mode changes; require confirmation; reject stale or missing policy; default new contexts to PAPER; never silently fall back between PAPER and LIVE. **Accept when:** transition, authorization, stale-version, and failure-mode tests pass and the API read-back is authoritative.
- [ ] **M4-3 — Add separate PaperExecutor and LiveExecutor ports.** Keep PaperExecutor independent of exchange clients. Register a live executor only when owner approval, deployment policy, credentials, and eligibility all pass. **Accept when:** default configuration cannot instantiate or call a LiveExecutor and architecture tests prove strategies/routes cannot bypass the execution service.
- [ ] **M4-4 — Implement the first approved live exchange adapter.** Use narrowly scoped server-side credentials and explicit idempotency, timeout, error, and reconciliation behavior. No withdrawal or transfer permissions. **Blocked on M4-1 and provider selection.**
- [ ] **M4-5 — Add user-directed live orders behind the mode and risk gates.** Re-check ownership, mode-policy version, product allowlist, and risk immediately before submission; distinguish accepted orders from fills. **Accept when:** tests prove PAPER never reaches the live API, LIVE never becomes a paper fill, and uncertain provider outcomes remain explicit.
- [ ] **M4-6 — Add bot LIVE mode after user-directed live rollout.** Require per-bot enablement, owner authorization, idempotent scheduling, bounded concurrency, mode re-check at execution time, reconciliation, and emergency stop. **Blocked on M4-5 and a separate bot-live approval.**
- [ ] **M4-7 — Stage rollout and operational controls.** Verify sandbox/contract behavior, run a limited approved pilot, monitor risk/data/order uncertainty, and prove global and per-context kill switches. **Accept when:** the runbook, observability, rollback, and fault-injection tests are verified.

## Cross-cutting acceptance checklist

For each implementation task:

1. Add deterministic unit tests before or with the code; mock external network calls in normal tests.
2. Add FastAPI route tests for status code, schema, error body, and no-side-effect behavior.
3. Run `python -m unittest discover -s tests -v` and relevant syntax checks.
4. For UI changes, run the app locally, verify the affected view at desktop and narrow viewport widths, and check browser console/network errors.
5. Review dependencies against actual direct imports. Do not add packages used only by disconnected legacy code.
6. Confirm the safety invariants above, update this plan's checkbox/evidence, and update the concise README summary.

## Explicit non-goals for Milestones 0–3 (later capability requires separate design and approval)

- Live trading, order placement/cancellation, withdrawals, fund transfers, or “live mode” toggles.
- Exchange API keys, wallet signing, or authenticated exchange account/balance access.
- Cloud deployment, multi-user production auth, or persistent user data.
- Unspecified strategy logic, unspecified risk tolerances, or invented portfolio values.
- Additional exchanges/DEX integrations as part of the first strategy/risk/paper integration.
