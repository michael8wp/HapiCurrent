# HapiCurrent — Current Reconciled Build Plan

**Status:** Canonical current TODO list, reconciled against `BUILD_PLAN.md`, `BUILD_PLAN_PH2.md`, and the active app source/tests.  
**Safety boundary:** Public Coinbase market data is read-only. This plan does not authorize authenticated account access, credential collection, exchange writes, or live trading.

This file is the current status and sequencing source. The two older build plans remain available as design history; their checkbox state and repository-baseline claims are not authoritative where they conflict with this file or the active code/tests. Keep the README concise and link here.

## Assumptions and owner direction

1. The app remains a local, single-user development app until an authentication/security design is approved.
2. The owner’s stated target is: Overview itemizes connected-account balances and bot allocations; Settings manages account connections and bot keys; Trading is user-directed and scoped to the selected pair; Bots monitors paper/live bot activity.
3. Paper execution uses local simulation books and a validated intent/executor boundary that could later support a separately gated live executor. This is an architecture direction, not authorization to build or enable live execution.
4. I assume the first paper-simulation slice can be built for the existing local/single-user boundary before authentication, provided it does not access exchange accounts or store exchange credentials. Multi-user/account ownership and connected-account features must wait for the security decisions below.
5. Do not invent seed balances, fill/partial-fill rules, fee/slippage assumptions, persistence/restart behavior, account ownership semantics, credential custody, or live-trading policy. Record owner decisions before dependent implementation.
6. Environment variables are process configuration, not durable secret storage. Do not put credentials in browser storage or the distributable project; choose server-side secret custody only after the security design.
7. Coinbase historical candles and the live latest-trade ticker are separate data products. A ticker update does not reconstruct or update an OHLC candle.

## Verified state of the active app

### Implemented and tested

- `run.py` serves the SPA, health endpoint, public Coinbase USD product catalog, public historical candles, scoped `/ws/v1` ticker feed, and versioned strategy/risk/paper-portfolio endpoints.
- `backend/market_data.py` and `backend/market_stream.py` provide the active Coinbase public data path, heartbeat/status handling, bounded trade-gap recovery, and explicit local queue-eviction notices.
- Market subscriptions are limited to the selected product/timeframe; unsubscribe, selected-pair change, and upstream-task cancellation have route tests.
- `contracts.py` contains active market, strategy-signal, risk-evaluation, and paper-snapshot contracts. `backend.strategy` evaluates one selected XRP-USD signal candidate. It is request-time, signal-only, and not validated as a profitable strategy.
- `backend.risk.evaluate_risk` is deterministic and side-effect-free. It requires explicit policy, quote, portfolio, and venue inputs; it does not reserve funds.
- `backend.paper_portfolio.PaperPortfolioState` holds an in-memory, explicitly supplied PAPER snapshot. `GET /api/v1/portfolio/paper` reports `unconfigured` until one exists. There is no normal app/API path to create a snapshot, no ledger, and no simulated fills.
- Overview and Analytics read the paper snapshot and present explicit empty/unconfigured states. Bots shows a one-shot strategy preview. Trading is informational and exposes no order controls. Settings says account connections and credential storage are not implemented.
- The Markets chart-sizing repair is present in `frontend/js/pages/markets/index.js`: it sizes on creation, observes container changes, and repaints after candle updates. A fresh cache-disabled tailnet browser check loaded BTC history, switched to ETH with BTC unsubscribe/ETH subscribe, loaded ETH history, showed `Live · ETH-USD 1m`, and recorded no browser errors. A ticker sample captured 23 ETH events; it did not show a 10-second polling path.
- Latest recorded verification for that change: 11 focused frontend tests and 86 full-suite tests passed; Python compile, JavaScript syntax, and `git diff --check` passed.

### Explicitly not implemented

- No authentication/session or ownership service; connected exchange accounts, account balances, and bot-key management are not available.
- No persistent paper ledger, paper order/intention endpoint, simulated fill model, `PaperExecutor`, bot runner/lifecycle, or trade history.
- No multi-strategy registry beyond the one supported preview candidate; the candidate does not itself define an approved automated entry/exit/fill policy.
- No exchange write client, LIVE mode toggle, live executor, order submission, transfers, or withdrawals.

## Reconciliation of the older plans

- `BUILD_PLAN.md` M0-1–M0-4 and M1-1–M1-6 are the completed baseline. Preserve the important limitation: M1-1 is an in-memory snapshot holder, not execution or persistence; M1-3 is a signal-only candidate; M1-4 added the domain routes; M1-5 added UI previews/status; M1-6 reports local queue eviction without claiming provider recovery.
- `BUILD_PLAN_PH2.md` is stale in its baseline text: it says the active app lacks strategy/risk/portfolio routes, while `run.py` and route tests show those routes exist. Its PH2-A1 is partly fulfilled for active domains, but future execution-context/receipt contracts remain intentionally absent. PH2-A5’s preview-candidate selection is complete, but automation-specific entry/exit and fill decisions are not. PH2-B2’s single candidate evaluator and PH2-B5’s versioned routes exist; a general registry and any future paper-execution contracts remain open. PH2-B4’s basic empty/configured GET behavior exists; ledger-backed query/valuation behavior does not.
- Keep the two plans unchanged as historical design references unless a future migration explicitly archives them. This file owns the reconciled current checkboxes and next-task ordering.

## Ordered TODOs

### C0 — Preserve the verified read-only baseline — complete

- [x] **C0-1 — Keep M0/M1 boundaries intact.** Preserve current public-data scope, tested domain evaluation, explicit empty paper snapshot, selected-pair subscription, and no-execution UI. Continue to run the standard suite and browser checks for changes in these paths.
- [x] **C0-2 — Repair and verify first-load chart sizing.** Regression tests cover mount/container sizing and resize after candles are applied; live tailnet browser verification covers pair change, selected history, ticker status, and browser errors.

### C1 — Decide the local paper-book contract — open; owner decisions required

- [ ] **C1-1 — Define paper-book creation and persistence.** Decide whether the first local book is memory-only or persisted locally, how it is created/reset, and what explicit initial cash/assets (if any) are used. No fabricated seed capital. **Accept when:** lifecycle and restart behavior are written down and tests can distinguish unconfigured from configured state.
- [ ] **C1-2 — Define paper order and fill semantics.** Decide supported intent/order types, market/limit fill rules, partial fills, price source/timing, fees/slippage, precision/rounding, and behavior on stale/incomplete/gapped data. **Accept when:** deterministic examples cover fill, rejection, and uncertain/pending outcomes; no implicit costs or fills remain.
- [ ] **C1-3 — Confirm shared execution-port contract.** Define the validated order intent and receipt fields shared by paper and a future explicitly gated live executor. During this phase only the paper executor may be constructible. **Accept when:** API/domain contracts are typed and an architecture test proves strategy/UI/routes cannot call an exchange writer directly.

### C2 — Implement the local paper simulator — depends on C1

- [ ] **C2-1 — Add an append-only paper ledger and `PaperExecutor`.** Record intents, risk decisions, simulated fills/rejections, balance changes, timestamps, and provenance. Use atomic reservation, deterministic replay, and idempotency/duplicate-intent rejection. Reuse the pure risk evaluator but make reservation/commit atomic. **Accept when:** tests cover concurrent attempts, duplicate retries, insufficient cash/exposure, rounding, rollback, PnL accounting, replay, and isolation; the executor has no exchange-client dependency.
- [ ] **C2-2 — Add paper-only service/API operations.** Provide the minimum route(s) for submitting an explicitly paper intent and reading ledger/receipt state. Keep the existing public-market routes independent. **Accept when:** route tests prove paper actions never make network writes, errors are explicit, and unknown/invalid/stale inputs cannot be reported as fills.
- [ ] **C2-3 — Connect Trading and paper reporting UI.** Trading uses the selected product context and shows persistent PAPER state, risk decisions, and simulated receipt/fill status. Overview/Analytics show only ledger-backed paper balances and verified history. **Accept when:** browser checks cover success, rejection, empty state, stale/incomplete data, API failure, and narrow layouts; no LIVE control is present.

### C3 — Add paper bot lifecycle and monitoring — depends on C2; ownership decisions required before multi-user use

- [ ] **C3-1 — Specify paper-bot behavior.** Define bot IDs/configuration, candidate-to-intent rules, explicit entry/exit/stop behavior, scheduling, start/stop states, restart recovery, limits, and data-gap handling. Separate the signal-preview candidate from execution rules. **Accept when:** each state transition and emitted paper intent has deterministic tests and no implied live action.
- [ ] **C3-2 — Implement PAPER-only bot lifecycle and monitoring.** Use idempotent start/stop requests, bounded scheduling, risk checks, durable state only if C1 chooses persistence, and link every paper fill to its bot/ledger. **Accept when:** tests cover retries, restart, duplicate schedules, stale feed, risk rejection, and no exchange writes; Bots reports state/history rather than only a one-shot preview.

### C4 — Approve identity, account ownership, and secret custody — required before account connections or keys

- [ ] **C4-1 — Write the authentication/security decision record.** Choose identity/session model, local-versus-hosted threat model, authorization/ownership matrix, CSRF/CORS, audit/log redaction, and recovery/revocation. **Blocked until owner decisions are approved.**
- [ ] **C4-2 — Choose server-side credential custody and permission policy.** Define storage/encryption, key scope, rotation/revocation, backup and packaging boundaries for user exchange credentials and bot keys. Never use browser storage; process environment variables alone are not durable secret storage. **Blocked on C4-1 and owner approval.**
- [ ] **C4-3 — Implement account connections and read-only balance views.** Settings manages authorized connections; Overview itemizes balances by connected account and bot allocation without merging unlike assets or inventing valuations. **Accept when:** account ownership/isolation, permission scope, stale/error status, and secret-redaction tests pass. Do not enable exchange writes.

### C5 — Harden bot/account ownership — depends on C4 and C3

- [ ] **C5-1 — Add owner-scoped bot and account APIs.** Enforce authorization, isolation, idempotency, and mode boundaries server-side. **Accept when:** positive and negative cross-owner tests cover every protected route and no credentials leak to browser/logs.
- [ ] **C5-2 — Bind bot allocations to the approved account model.** Define which account a bot can observe/use and how exposure is itemized on Overview. **Accept when:** ownership and risk limits are tested across bot/account boundaries; bots remain PAPER-only.

### C6 — Optional additional public market-data providers — only when selected

- [ ] **C6-1 — Select and document one provider.** Record public endpoints, supported products/timeframes, freshness/rates, recovery semantics, licensing, and whether credentials are required. **Blocked on provider selection.**
- [ ] **C6-2 — Implement and verify its read-only adapter.** Normalize product/candle/ticker data and expose source/stale/error metadata. **Accept when:** shared contract tests pass and a bounded provider smoke identifies the provider and selected product. No trading/write integration.

### C7 — Future LIVE capability — separate explicit approval; not current work

- [ ] **C7-1 — Approve live policy and threat model.** Specify first exchange, eligible products/order types, key permissions/custody, limits, confirmation/re-authentication, audit/reconciliation, kill switch, and incident response. **Blocked until explicit owner approval.**
- [ ] **C7-2 — Implement server-enforced mode and gated live executor.** Default new contexts to PAPER; make missing/unknown policy fail closed. The LIVE executor must be unavailable unless every approval, authorization, credential, risk, and deployment gate passes. **Accept when:** architecture and fault tests prove PAPER cannot reach live APIs and LIVE cannot silently become a paper fill.
- [ ] **C7-3 — Add live orders only after C7-1/C7-2 and a separately approved rollout.** No withdrawals or transfers. **Blocked until approval; do not start implementation from this plan alone.**

## Definition of done for each TODO

1. Acceptance criteria are met with deterministic tests; external network/provider calls are faked in the normal suite.
2. Relevant route and side-effect boundaries are tested; UI work is checked in a fresh browser at desktop and narrow widths.
3. The full documented test suite, relevant syntax checks, and dependency checks pass where applicable.
4. The current state and evidence are updated here and summarized in README only after verification.
5. No TODO is marked complete because a stub exists, a UI label exists, or an aspirational design document says it should exist.

## Verification commands

From the project root on Windows:

```powershell
.venv/Scripts/python.exe -m unittest discover -s tests -v
.venv/Scripts/python.exe -m compileall -q run.py contracts.py backend tests
node --check frontend/js/pages/markets/index.js
```
