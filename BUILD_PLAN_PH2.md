# HapiCurrent PH2 — Paper-First Trading Foundation, with a Gated Live Path

**Status:** Historical proposed design and backlog; current status and sequencing are superseded by [BUILD_PLAN_CURRENT.md](BUILD_PLAN_CURRENT.md). Keep this file as a reference for its paper-first architecture and future safety gates.

**Purpose:** Expand the next deep functional phase of `BUILD_PLAN.md`: connect strategy, risk, portfolio state, and the browser through tested services, while laying a safe architecture for eventual user and bot live-trading features.
**Not approval to:** enable live orders, collect credentials, connect an authenticated exchange, or expose an active live-mode control now.

## Interpretation and assumptions

1. **PH2 means the next substantial build phase**, not a claim that the primary plan's Milestone 2 (authentication/bots) is already underway. PH2 expands the current M0/M1 work into a deeper vertical build plan.
2. The intended eventual product includes user-directed and bot-directed live trading, selected through an explicit paper/live mode control. This is an end-state requirement, not current authorization to implement or activate exchange writes.
3. Until the live-readiness gates below are approved and passed, all implemented execution paths remain paper-only. Public Coinbase Exchange market-data access remains read-only.
4. Treat `run.py` and its route tests as the active web runtime. `Archived/Strategy/StrategyEngine.py`, `Archived/Risk/RiskManager.py`, `Archived/State/BookState.py`, `Archived/Data/DataAbstractionLayer.py`, and `Archived/Adapters/CoinbaseAdapter.py` are scaffolding or disconnected legacy, not trusted production services.
5. Keep the current local/single-user boundary until authentication and ownership decisions are made. Do not infer a strategy, risk budget, starting equity, fee schedule, persistence backend, first live exchange, or credential vault from placeholder values.
6. A paper/live selection must be a server-enforced policy for a specific execution context. The UI toggle is not the security boundary. Recommended scope: each bot has an explicit mode; user-initiated orders have a separately visible mode; a user/account eligibility policy can prohibit live mode. Confirm this model before implementation.

## End-state behavior

- A user can inspect strategy signals and risk results before any execution.
- Paper mode uses a local paper ledger and deterministic simulator; it never calls an exchange write API.
- When the product and security gates are explicitly approved, an authenticated user may enable live execution for an eligible context. Bots may use live mode only when explicitly enabled for that bot and owner-authorized.
- User and bot orders pass through the same validated intent, risk, authorization, idempotency, and audit pipeline. Only the final executor differs (`PaperExecutor` vs. an approved exchange-specific `LiveExecutor`).
- Live mode is never a client-supplied field that bypasses policy, never inferred from missing configuration, and never activated by a stale queued job. A missing/unknown policy denies execution. A newly created context starts in paper mode. A failed live request must not silently execute on paper or vice versa.
- Withdrawals, transfers, key export, and other fund movement remain out of scope, even after ordinary live order placement is approved.

## Repository evidence and current gaps

- `run.py` currently exposes health, public Coinbase products, candles, and a public ticker WebSocket. It has no strategy, risk, portfolio, authentication, bot, order, or execution-mode routes.
- `tests/test_app_unittest.py`, `tests/test_market_data.py`, and `tests/test_market_stream.py` exercise the current public read-only path; no domain-service integration tests exist yet.
- `Archived/Strategy/StrategyEngine.py` hard-codes a 4h/50-candle request, loads an always-empty strategy stub, prints errors, and returns empty lists for uninitialized state. It is not suitable as an API result without refactoring.
- `Archived/Risk/RiskManager.py` uses a simulated ATR, hard-coded quantity cap, ambiguous PnL units, and unapproved defaults. Do not reuse those values as actual user risk policy.
- `Archived/State/BookState.py` has `pass` methods, an `is_live` switch, and a paper helper that reports success without recording a fill. Its live helper is only a `NotImplementedError` placeholder.
- `Archived/Data/DataAbstractionLayer.py` returns `None`/empty lists and is not connected to the functioning public feed in `backend/market_data.py`.
- `Archived/Adapters/CoinbaseAdapter.py` is disconnected, imports an undeclared SDK, includes fake values, and contains `create_order`. Do not wire it into PH2. Replace its unsafe/incorrect parts only in a separately scoped adapter task after reference checks.
- `BUILD_PLAN.md` already establishes the public-data boundary, proposed read-only API routes, and no-live-trading guard for early milestones. This document expands those milestones and adds the future gated live path.

## Mode and execution design

### Mode semantics

- `PAPER`: execute only through a local simulator and paper ledger. No exchange write client or credential is available to this executor.
- `LIVE`: execute only through an authenticated, authorized, allowlisted live executor after every readiness gate is satisfied.
- The caller may request an operation but cannot override the server's effective mode. For mutating requests, require an authenticated principal, resource ownership, and an expected mode-policy version so a mode change cannot retarget a queued intent.
- Initial creation of a user/bot execution context selects `PAPER`. Unknown mode, missing policy, stale policy version, disabled live eligibility, failed risk checks, or unavailable live adapter must reject the live intent explicitly. Never silently fall back between live and paper.
- Mode changes require authorization, audit records, and a user-visible confirmation that identifies the affected user/bot context. A bot's mode is never changed by changing a separate manual-order mode.
- The mode toggle is unavailable in the early read-only milestones. When later introduced, it is displayed alongside a persistent mode label and a clear per-context status; the server returns the authoritative mode after every change.

### Proposed domain boundary (not existing code)

Introduce interfaces/models only as tasks reach them; keep side effects at the boundary:

- `ExecutionMode`: `PAPER | LIVE`.
- `ExecutionContext`: owner, scope (`USER | BOT`), context ID, current mode, policy version, live eligibility, and audit metadata.
- `OrderIntent`: unique intent ID, product ID, side, order type, quantity, optional limit price, source (user or bot), risk-policy version, and expected execution-policy version. Validate decimals, side/order-type combinations, exchange precision, and bounds before execution.
- `RiskDecision`: allowed/rejected, normalized quantity, reason codes, evaluated policy version, and data freshness. It must be reproducible from explicit inputs and server-owned limits.
- `ExecutionReceipt`: intent ID/idempotency key, effective mode, status, source, timestamps, and either simulated fills or exchange order identifiers. Never imply a fill when the executor only accepted an order.
- `ExecutionPolicy` resolves identity, mode, eligibility, risk limits, allowed products/order types, and adapter permissions. Strategy code, UI code, and route handlers may not call exchange methods directly.
- Executors implement a common port. `PaperExecutor` is the only executor wired during PH2. A `LiveExecutor` must not be instantiated or reachable until the explicit live milestone is approved.

### API outline

These are future/proposed contracts, not existing endpoints. Names and schemas are finalized during schema reconciliation and route tests.

- Existing first-stage read-only contracts remain: `POST /api/v1/strategy/evaluate`, `POST /api/v1/risk/evaluate`, and `GET /api/v1/portfolio/paper`.
- Later authenticated mode/read endpoints may expose the effective mode and eligibility for the requesting user's own context. Any mode mutation is authenticated, authorized, version-checked, audited, and returns the new server-authoritative policy.
- A future user order endpoint and bot order worker must create an `OrderIntent`, resolve the server policy, perform risk checks, and invoke the selected executor. No route may accept an arbitrary adapter name, credentials, or `effective_mode` override from the browser.
- Bot lifecycle endpoints are separately authorized and idempotent. Bot execution jobs capture the policy version and re-check ownership, mode, and risk immediately before execution.
- Domain errors use stable machine-readable codes (for example: `strategy_unavailable`, `risk_policy_unconfigured`, `mode_policy_stale`, `live_not_enabled`, `risk_rejected`, `adapter_unavailable`, `duplicate_intent`). Exact HTTP mappings are set in M0-2/M0-4 and route tests.

## Ordered PH2 backlog

Work in order. Each item is a bounded deliverable; keep the checked state synchronized with tests and evidence. Dependencies refer to the primary `BUILD_PLAN.md` M0/M1 tasks.

### PH2-A — Decisions, contracts, and isolation

- [ ] **PH2-A1 — Reconcile canonical domain schemas.** Depends on `BUILD_PLAN.md` M0-2. Define JSON-safe Pydantic/domain types for public candle/ticker data, strategy requests/results, risk requests/decisions, paper portfolio snapshots, execution context, and error responses. Separate market-data fields from account/portfolio fields. **Accept when:** valid/invalid serialization tests exist, names/units are consistent across Python and docs, and the OpenAPI schema contains no legacy order/credential contract.
- [ ] **PH2-A2 — Write the execution-mode decision record.** Record the mode scope for manual orders and bots, who may enable LIVE, confirmation/re-authentication requirements, mode-change behavior for queued tasks, and live eligibility policy. **Blocked on owner decision.** Recommended starting point is PAPER-only by default and bot-scoped mode with account-level live eligibility. **Accept when:** the decision is approved and the state machine has transition and denial tests.
- [ ] **PH2-A3 — Choose paper portfolio initialization and persistence.** Decide whether PH2 uses an in-memory ledger or a local database, how a user creates a paper book, and how seed balances are explicitly configured. No magic seed equity. **Blocked on product decision for seed/currency;** technical implementation may support an empty ledger before a seed is configured. **Accept when:** restart/isolation expectations are documented and tests prove no paper state leaks across app instances/owners.
- [x] **PH2-A4 — Define server-side risk policy inputs.** Owner-proposed XRP-USD spot/long-only v1 test policy is explicit: risk 3% of paper equity (USD cash + holdings marked at bid; cold storage excluded), stop required below entry reference, 25% per-position/50% total exposure, max 1 position per strategy/2 per account, no adds, 5-second quote age, 0.40% fees each side, 0.05% entry slippage, 0.10% stop slippage, and 3x round-trip-cost floor. These are proposed test values, not proven-optimal or implicit runtime defaults. `$1.00` entry/`$0.90` stop are assumed test-fixture prices, not user-provided market defaults. Daily loss/drawdown remain disabled. Pure evaluator inputs and decision boundaries are defined in `contracts.py`/`backend/risk.py`; stateful atomic reservations, duplicate-ID rejection, and equity/PnL/peak telemetry remain required in the ledger/execution integration (PH2-C2), not in the pure evaluator. **Evidence:** focused deterministic risk tests cover sizing, stop, cost-floor, stale quote, position limits, no-add, SELL cap, malformed/non-finite inputs, venue minimum/step, and read-only behavior.
- [ ] **PH2-A5 — Select the first strategy.** Supply strategy ID, entry/exit rules, timeframes/lookback, signal semantics, and handling for stale/incomplete candles. **Blocked on product input.** Build the registry interface without claiming the no-op stub is a strategy. **Accept when:** rules have examples and a deterministic fixture dataset.

### PH2-B — Read-only domain services

- [ ] **PH2-B1 — Build the public data service adapter.** Wrap the existing `backend.market_data` functions behind injectable interfaces for product/candle inputs used by strategy evaluation. Do not route through `Archived/Data/DataAbstractionLayer.py`'s empty stubs or `Archived/Adapters/CoinbaseAdapter.py`. **Accept when:** unit tests cover normalization, invalid symbols/timeframes, stale/incomplete data, and provider errors without live network calls.
- [ ] **PH2-B2 — Implement a strategy registry and evaluator.** Replace dynamic placeholder loading with explicit registration and typed strategy interfaces. Evaluations consume immutable candle inputs and return signals plus source/freshness metadata; they do not mutate state or execute orders. **Accept when:** unknown strategy is distinguishable from no signal, and tests cover signal/no-signal/invalid/incomplete data.
- [x] **PH2-B3 — Implement pure risk evaluation.** `backend/risk.py` evaluates an explicit candidate, policy, account/venue context, and evaluation time using Decimal inputs; it does not reserve or mutate ledger state. It requires a stop below the entry reference for BUY, includes entry/exit fees and slippage in risk sizing, applies position/total exposure and cash caps, rounds down to the venue step, rejects stale quotes/unsupported products/open-position conflicts, and limits SELL to supplied unreserved holdings without entry limits. **Evidence:** 14 focused risk tests pass; full suite passes (60 tests), compileall succeeds, and `uv pip check` reports all dependencies compatible. Stateful atomic reservation, duplicate-ID rejection, and account telemetry remain PH2-C2.
- [ ] **PH2-B4 — Implement read-only paper portfolio query.** Return a typed paper snapshot with explicit mode/source/as-of fields. For empty or unpriced holdings, return an explicit empty/unvalued state; do not invent a live balance or current valuation. **Accept when:** tests cover empty ledger, multiple assets, stale/missing prices, currency mismatch, and owner isolation boundary (where auth exists).
- [ ] **PH2-B5 — Add versioned evaluation routes.** Implement strategy/risk/portfolio routes from the canonical schemas using dependency injection and explicit error mapping. Keep the existing market routes unchanged. **Accept when:** route tests cover happy path, invalid input, unconfigured strategy/policy, provider failure, incomplete data, and no side effects.

### PH2-C — Paper simulation vertical slice

- [ ] **PH2-C1 — Define paper fill model.** Decide how market/limit intents are filled, how fees/slippage are represented, what happens when price history is incomplete, and how quantity/precision is rounded. Mark results as simulated. **Blocked on product decisions for fee/slippage and fill semantics.** No “success” receipt without a recorded fill or explicit accepted/pending status.
- [ ] **PH2-C2 — Implement append-only paper ledger and `PaperExecutor`.** Atomically reserve risk/exposure/cash before accepting an entry; reject duplicate order/intent IDs and make retries idempotent. Record intent, risk decision, simulated fill/rejection, balance changes, and audit metadata; log equity, realized/unrealized PnL, and peak equity while daily loss/drawdown limits remain disabled. `PaperExecutor` has no exchange adapter dependency. **Accept when:** deterministic transaction tests cover concurrent reservation, duplicate requests, balances, insufficient funds/exposure, rollback on failure, PnL/peak telemetry, and ledger replay.
- [ ] **PH2-C3 — Add a paper-only execution service.** Route eligible intents through policy -> risk -> `PaperExecutor`. The active composition root must be incapable of constructing a live executor in PH2. **Accept when:** dependency-boundary tests prove no exchange write client is reachable and paper actions never make network writes.
- [ ] **PH2-C4 — Connect Trading/Portfolio UI to paper APIs.** Show the persistent PAPER label, account/book selection if implemented, empty/unconfigured states, risk rejection reasons, simulated fill status, and timestamps/source. No live mode toggle yet. **Accept when:** browser tests cover success, reject, empty, stale, duplicate, and API-failure states at desktop and narrow viewports; existing Markets behavior still passes.

### PH2-D — User and bot ownership foundation

- [ ] **PH2-D1 — Approve authentication and authorization architecture.** Decide identity/session model, local vs hosted threat model, CSRF/CORS, secret handling, audit/log redaction, account ownership, recovery, and revocation. **Blocked until approved.**
- [ ] **PH2-D2 — Define bot lifecycle and persistence.** Specify owner-scoped bot IDs, allowed states, scheduling/worker model, start/stop idempotency, restart recovery, concurrency limits, and risk-policy versioning. Bots start in PAPER. **Blocked on PH2-D1 and product decisions.**
- [ ] **PH2-D3 — Implement owner isolation and bot APIs in PAPER only.** Cover authentication, authorization, cross-owner isolation, idempotent lifecycle requests, and bot state recovery. Do not enable LIVE jobs. **Accept when:** every protected route has positive and negative authorization tests and no credentials reach the browser/logs.

### PH2-E — Live-trade readiness and explicit paper/live toggle

- [ ] **PH2-E1 — Approve a live trading threat model and product policy.** Select first exchange, allowed products/order types, key custody method, API key scopes, max order/exposure/loss limits, user confirmation, kill switch, audit retention, incident response, and whether live starts with user-directed orders only. **Blocked on explicit owner approval.** No adapter implementation before this record.
- [ ] **PH2-E2 — Implement server-side execution mode policy and toggle.** Persist mode per approved execution context, default new contexts to PAPER, require authenticated owner authorization and confirmation to enter LIVE, version every policy change, and show effective mode on readback. A UI switch is only a request; server policy is authoritative. **Accept when:** transition, stale-version, unauthorized, unavailable-live, and fail-closed tests pass.
- [ ] **PH2-E3 — Add a gated executor registry.** Keep `PaperExecutor` always available. Register a `LiveExecutor` only when deployment policy, owner approval, credential availability, and live eligibility all pass. The mode resolver must not accept browser-selected adapter IDs or credentials. **Accept when:** dependency injection and configuration tests prove the default app cannot instantiate or call a live executor.
- [ ] **PH2-E4 — Implement the first approved live adapter.** Use official documented APIs, server-side narrowly scoped credentials, order-only permissions, explicit timeout/retry/idempotency semantics, and exchange response reconciliation. Do not implement withdrawals/transfers. **Blocked on PH2-E1 and provider selection.** **Accept when:** sandbox/contract tests cover authorization, invalid orders, rate limits, duplicate submission uncertainty, cancellation policy, and reconciliation; secrets are redacted and never serialized.
- [ ] **PH2-E5 — Add user-directed live order flow behind the mode gate.** Require a current mode-policy version, re-evaluate risk at submission, display a confirmation summary, and report exchange acceptance separately from execution/fill. **Blocked on PH2-E1–E4.** **Accept when:** end-to-end tests prove PAPER cannot reach live API, LIVE cannot silently paper-fill, and rejected/uncertain outcomes remain explicit.
- [ ] **PH2-E6 — Add bot LIVE mode only after user order rollout.** Per-bot mode, owner permission, risk policy, idempotency key, bounded scheduling, position/order reconciliation, emergency stop, and restart recovery are required. **Blocked on PH2-E5 plus a separate bot-live approval.** **Accept when:** multi-cycle fault-injection tests prove no duplicate orders or mode drift after reconnect/restart.
- [ ] **PH2-E7 — Stage rollout and operational kill switch.** Start with sandbox, then explicitly approved limited live pilot; monitor rejects, stale data, order uncertainty, exposure, and drawdown. Provide server-side global and per-context disable. **Blocked on approval.** **Accept when:** a documented runbook and tests show kill-switch behavior and safe recovery.

## Decision gates that must remain visible

Do not turn these unknowns into code defaults. Track each as a decision or leave its dependent task blocked:

- First strategy and signal rules.
- Risk budget, daily-loss definition/timezone, exposure limits, price/quantity precision.
- Paper starting balances, ledger persistence, fees, slippage, and fill semantics.
- Paper/live mode scope and who can switch it; confirmation/re-authentication policy.
- Authentication provider and server-side credential custody.
- First live exchange, exact credential scopes, supported order types/products, and sandbox availability.
- Whether initial live capability is manual/user-directed only; bot live execution should follow as a separate approval.

## Verification and release gates

### Every PH2 task

1. Add deterministic unit/contract tests; normal tests must mock provider/network calls.
2. Add API tests for status, schemas, error codes, authorization (when applicable), and side-effect boundaries.
3. Run `python -m unittest discover -s tests -v`; run relevant JavaScript syntax checks for frontend changes.
4. For UI work, launch the local app and verify desktop/narrow layouts, API/network behavior, console errors, and explicit freshness/mode labels.
5. Verify dependency changes against direct imports. A pass in the existing environment does not prove clean installation.
6. Update both build documents and README only after acceptance criteria are actually met.

### Before any LIVE capability is considered complete

- Written approval for the live design and selected provider exists.
- New contexts default to PAPER; mode and owner are checked server-side for every intent.
- Risk, allowlist, idempotency, precision, reconciliation, audit, and kill-switch tests pass.
- Live credentials are server-side, narrowly permissioned, redacted, revocable, and never exposed to browser code/logs.
- Sandbox/contract tests and a limited rollout runbook are verified.
- An explicit owner action enables LIVE; otherwise no live executor is reachable.

## Relationship to the primary plan

`BUILD_PLAN.md` remains the top-level sequence and short project roadmap. This file is its detailed PH2 child plan for the safe strategy/risk/portfolio integration and the later, separately gated user/bot live-trading path. Update the primary plan's checkboxes when child tasks are completed; do not duplicate task completion state across both files.