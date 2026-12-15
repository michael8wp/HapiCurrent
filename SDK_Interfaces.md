# HapiCurrent Domain and SDK Interface Contract

This document describes the tested contracts in `contracts.py` and their relation to the running app. It replaces the earlier speculative adapter/write contract. These schemas define data shape only; they do not implement trading, risk policy, persistence, authentication, or authorization.

## Time and ordering

**Required for new domain work.** `backend/time_us.py` and `frontend/js/core/time_us.js` implement the instant codecs. The opening journal persists receipt and processing precision. Exchange evidence is a standalone codec, not a live execution store. This is not a description of every existing v1 field.

- **Instant:** signed 64-bit Unix microseconds since 1970-01-01T00:00:00Z, inclusive range `-9223372036854775808` through `9223372036854775807`. Use checked Python integers, Rust `i64` and SQLite `INTEGER`. Reject booleans, floats and overflow; never round, wrap or saturate. Resolution does not guarantee clock accuracy.
- **Wire:** new JSON instants use canonical base-10 strings (e.g. `"-1"`, `"0"`); parse to `BigInt` in JavaScript, never through `Number`. Localize only for display. A calendar library with a narrower range must report an explicit conversion failure without changing the stored value.
- **Meaning:** distinguish `exchange_time_us`, `received_time_us`, `accepted_time_us`, `executed_time_us` and `recorded_time_us`. Missing provider time is not receipt time. Use explicit units and checked integer conversions, never magnitude guessing. Reject unrepresentable sub-microsecond precision unless a documented adapter policy preserves the original evidence.
- **Precision-sensitive records:** `WallSample` uses `{"unix_us":"-1","remainder_ns":999}` for one nanosecond before the epoch. Floor division keeps the remainder in 0–999. Use `parsePreciseTime`/`formatPreciseTime` with JS BigInt; Rust uses i64 + u16 with i128 intermediates (`tests/fixtures/precise_time.rs`). Never pack epoch nanoseconds into signed i64. The opening projection adds `as_of_remainder_ns`; v1 HTTP deliberately displays only the floor microsecond. Schema v2 adds nullable `received_remainder_ns` and `processed_remainder_ns` to openings; NULL means unknown, not zero. Back up before upgrade; restore the backup for older code.
- **Source evidence:** `backend/source_time.py` accepts bounded plain signed decimal Unix seconds or UTC ISO timestamps ending in Z. Preserve the original token before float conversion (`parse_float=str` for timestamp tokens). Store `raw` and `encoding` together; trailing zeros describe supplied digits, not measured accuracy. Keep missing sources absent. Nonzero sub-ns digits survive as evidence only; exact conversion fails rather than truncating. Never infer time from a cursor. Existing public feed routes are unchanged.
- **Clock:** inject wall time into services. Use a separate monotonic source for elapsed durations, deadlines and retries; do not store its readings as UTC or reuse them across restarts. `backend/clocks.py` provides SystemClock, ManualClock and ReplayClock. WallSample keeps the nanosecond remainder alongside the floor microsecond Instant. Deadline uses only monotonic nanoseconds. Replay consumes explicit run-relative elapsed offsets, never raw host ticks or differences between UTC samples.
- **Order:** assign a durable sequence within each journal stream at commit. Preserve posting order within a transaction and provider cursors separately. Equal or decreasing timestamps never determine replay order. Sequence is not a command idempotency key. `backend/journal_order.py` validates contiguous single-stream slices with positive i64 sequences and zero-based posting indices. A command can produce multiple events. Provider cursors are opaque, not sort keys. Exchange time may be absent; receipt and processing times are required. The caller verifies checkpoint boundaries. Durable allocation is not implemented.
- **Compatibility:** `/api/v1` candle `time` remains numeric Unix seconds. Existing ticker, snapshot, strategy and risk date-time fields retain their v1 representations. Convert at adapters, not by reinterpreting stored numbers. Breaking wire changes require a new API version.

## Paper book opening (internal only)

`backend/paper_books.py` is the in-memory reference. `backend/sqlite_books.py` persists openings and later internal events in schema v9. Each book starts its own stream at sequence 1; integer units are canonical decimal text and timestamps are signed SQLite integers. One immediate transaction records the command and ordered balancing postings. Reads rebuild the projection from postings. Unknown schema versions are rejected. Empty funding creates no monetary postings. The optional selected-book v1 view returns 409 if numeric or calendar conversion would lose information; it does not invent equity.

Book IDs and command IDs are scoped to the parent account. Retrying the same validated opening (including row order) returns the original snapshot; conflicting reuse or reopening fails. The reference registry scopes retries to its lifetime; SQLite preserves them across restarts. Use a trusted asset precision map. The reference caps expanded unit counts at 128 digits to bound exponent expansion, not as a venue policy. Opening snapshots encode signed units, sequence and UTC microseconds as decimal strings with integer asset scales. The v1 portfolio endpoint is unchanged.

## Offline paper previews

`backend.paper_profiles.PaperMarket.limit` checks a simulated buy or sell against a frozen BTC/USD spot snapshot. Supply decimal strings and the local base scale. A price off the venue grid is rejected, not rounded. Post-only checks the instruction, not whether the order would cross. Coinbase quote bounds are modeled against exact price × size.

`allocation_status` checks a separate asset `allocate` grant against parent free units. The caller supplies the matching parent projection and uses the same atomic scale for amounts and caps. Reserved units are unavailable. Neither preview verifies exchange access, reserves funds, moves assets or submits orders.

`backend.manual_funding.check_funding` compares a deposit request against a separately supplied book, bot scope and current holding. The core must supply the initiator independently; a request cannot declare itself manual. The guard checks identity, scale, current simulated permissions, caps and free units. It does not authenticate callers or post transactions. Never reuse a prior decision to move funds.

## Paper funding, holds and lots (internal only)

`SQLiteBooks.fund`, `return_to_parent`, `hold`, `release`, `parent_hold` and `parent_release` append events after the opening in one contiguous stream per book (sequence 2 onward); no HTTP route calls them. Schema v4 adds an append-only `holds` table to v3 `funding`; v5 adds append-only `parent_events`; v6 adds append-only `trades` and `cost_policies`; v7 adds append-only `archives`, `restores` and `deletions`; v8 makes each deletion carry the SHA-256 of its export file; v9 adds append-only `orders` and `order_events`. Upgrades from v1–v8 run in one immediate transaction; back up first. Each event posts two balanced legs: parent `available` → `bot:<id>` (manual funding), `bot:<id>` → `available` (manual return of free units only), `bot:<id>` → `held:<id>` (bot hold) and back, and `available` → `reserved` (manual parent hold) and back. Funding, returns and parent holds require a core-supplied manual-user initiator. The writer re-reads the journal and rechecks scope, scale, current simulated grant and free units inside the transaction. A hold spends only that bot's free units; a parent hold spends only parent free units and needs no bot grant. A release returns one whole open hold to its own owner; neither releases nor returns are blocked by a revoked grant.

`hold` and `parent_hold` accept an optional pure `risk(request, holding, now)` callable. It runs inside the write transaction with the re-read holding and returns `None` to allow or a reason to reject; a rejection or exception rolls back with no new event. It must not perform I/O. It is a simple placeholder that later order-intent risk may replace. Command IDs are scoped to the parent account across openings and events; an identical retry returns the original transaction, and any other reuse fails.

`allocation` reports parent free and reserved units and each bot's free and held units; the parent total counts each unit once. `lots` returns lots per ledger for one asset (`backend/lots.py`). A lot keeps its opening posting key and acquisition time through internal moves. Basis is an exact fraction or `None` (unknown, not zero). Internal moves never realize P&L. With several lots in a ledger, moves follow the one global cost policy; without a policy they are rejected.

## Paper fills, cost policy and performance (internal only; simulation reporting, not tax guidance)

`backend/performance.py` defines `CostMethod` (`fifo`, `lifo`, `average`), `CostPolicy`, `TradeFill`, `Mark` and `Position`. `SQLiteBooks.set_cost_policy(method, command_id=..., initiator=...)` (manual user only) is the user's single, database-wide cost-accounting selection. Every book and every bot inherits it. It can be selected and revised freely until any book records its first trade; that trade locks it permanently for all books, across restarts. `cost_policy()` returns the method, revision and lock state, or `None` before a selection. A trade in any book without a selection is rejected (`cost_policy_required`). Opening, funding, returns and holds do not lock. Policy command IDs are their own database-wide namespace; retrying a selection returns it, and reusing the ID for another method conflicts. Schema v6 stores the revisions in an append-only table with no account or book column.

`record_trade(fill, command_id, selected_book)` records one paper execution for the parent (`bot_id=None`) or one bot, spending free units only. It is an internal contract for the future paper executor, not an order route. Each fill posts balanced legs against `market` (and `fees` for a known fee in base or quote). A buy creates a lot at the execution instant whose basis is the quote spent plus any quote fee. A sell consumes lots by policy. A partial lot splits exactly with proportional basis. Fee semantics:
- `fee_units=0` is a known zero.
- `None` is missing.
- A fee amount with `fee_asset=None` is an unknown currency.
- Missing and unknown-currency fees post nothing and make basis or realized P&L unknown.
- Fees in a third asset are rejected.

An identical retry by command or execution ID returns the original transaction; any changed payload conflicts. Execution IDs are unique per parent account.

`performance(account, book, quote=..., marks=..., as_of=Instant, max_age_us=...)` returns per-owner, per-asset units, basis, realized and unrealized P&L as exact fractions of quote atomic units. Results are unknown (`None`) rather than zero when basis or fees are unknown, or when the explicit `Mark` (whole quote per whole base, decimal text) is missing, future or older than `max_age_us` at `as_of`. The `reason` field explains which. Opening balances carry unknown basis. The host clock is never read.

## Paper reset, archives, restore and deletion (internal only; simulation only)

`SQLiteBooks.archive(account_id, book_id, command_id=..., initiator=..., successor=None)` is a manual-user-only reset. It closes one book (one run) and returns a `backend/archives.py` `Archive` (account, book, command, last sequence, optional successor book, archive instant and remainder). With `successor`, an `OpenPaperBook` for a new book ID in the same account, the fresh book opens in the same transaction; nothing carries over from the archived book. An archived book stays readable through `snapshot`, `allocation`, `lots` and `performance`, unchanged across restarts. Every later write to it (funding, return, holds, parent holds, trades) is rejected (`book_archived`), and database triggers reject raw inserts. Open bot or parent holds block archival (`open_holds`); nothing is released implicitly. `archive_status(account, book)` returns the current archive or `None`; `archives(account)` lists currently archived books in order.

`restore(account_id, book_id, command_id=..., initiator=...)` (manual user only) returns the current archive to active as the same standalone book and returns a `Restoration`. Balances, lots, holds and history are unchanged and writes are accepted again. There is no target book: a restore never merges into another book. Restoring an active book fails `book_active`. A restored book can be archived and restored again.

`deletion_warning(account_id, book_id)` describes a permanent deletion of an archived book (`DeletionWarning`: archive command, last sequence, trade count, `warnings` such as `permanent_deletion`, `has_trades`, `has_orders` and, defensively, `pending_orders`, and a confirmation `token`). `delete_archive(account_id, book_id, command_id=..., initiator=..., confirmation=token, export_path=path)` (manual user only) first writes a self-contained JSON export of the book, then deletes all of that book's rows in one transaction and returns a `Deletion` with `export_sha256`. The export holds the opening, postings, funding, holds, parent events, trades, archive and restore rows and the global cost-policy history; integers are decimal strings and there are no floats. It goes to a new file: the temporary file is fsynced and read back, then linked into place, and an existing file is never replaced (`export_exists`; a missing, non-directory or unwritable location is `export_unwritable`; a blank or non-path value is `invalid_export_path`). The SHA-256 of the file is stored on the deletion record (v8 enforces 64 lowercase hex). If any step fails the book stays intact and the new file is removed. A missing or stale token fails `confirmation_required`; an active book fails `book_active`. Deletion is permanent: the export file is the only remaining copy, there is no import, and the book can never be read, restored or reopened (`book_deleted`). Only the small `Deletion` record stays, which retires the book ID and keeps the global cost policy locked if the deleted book had trades. Other active and archived books are untouched.

Archive, restore and deletion retries with the same command ID return the original record (a deletion retry returns the stored record, including `export_sha256`, without touching the export file); a changed payload, including a different `export_path`, conflicts. A deletion made under v7, before exports were required, has `export_sha256=None`. These command IDs share the account's command namespace. The global cost policy never unlocks through reset, restore or deletion. Schema v8; no HTTP route calls these methods. This is a paper simulation only.

## Paper order lifecycle (internal only; paper simulation only)

`backend/orders.py` defines `OrderIntent`, `OrderFill`, `OrderReceipt`, `OrderEvent` and the enums `OrderSide`, `OrderType`, `TimeInForce`, `TradingMode` and `OrderState` (`open`, `partially_filled`, `filled`, `cancelled`, `expired`, `rejected`). An intent names account, book, `client_order_id` (the idempotency key in the account; no whitespace or `#`), `bot_id` (`None` for a manual parent order), initiator, base/quote assets and decimal places, side, integer `base_units`, order type, `limit_price` as decimal text (whole quote per whole base), time in force, optional `expires_us` (`Instant`) with optional `expires_remainder_ns` (0–999, only with an expiry; `None` means unknown precision) and mode. Amounts are exact integers; the limit is compared as an exact fraction; no floats.

`SQLiteBooks` is the single executor. `submit_order(intent, scope=..., profile=..., risk=None)` either accepts the order, reserving through a PB-03 hold (buy: quote rounded up to the limit value; sell: base units), or durably rejects it with a reason. Rejections include `unsupported_order_type` (market orders until execution rules exist), `unsupported_time_in_force` (IOC/FOK), `invalid_expiry`, `limit_price_required`, `unsupported_product`, `insufficient_free_units`, permission or scope results, and risk results. `mode=live` is refused with `live_mode_forbidden` and nothing is stored. A manual parent order needs the manual user; a bot order needs the bot's initiator plus its scope and profile. The optional `risk(intent, holding, now)` hook runs inside the writer transaction and must be pure.

`fill_order(account, book, client_order_id, OrderFill, command_id=...)` is executor-internal (fills will come from the paper fill model). In one transaction it records the fill event, releases the order's hold, records the trade (PB-04 lots and the global cost policy apply) and re-holds any remainder. `OrderFill.executed_remainder_ns` is the source's 0–999 ns remainder, or `None` when the source is only microsecond-precise. Time rules follow TIME-05 and never read an unknown remainder as 0 ns: a fill is `fill_before_order` only when provably earlier than the order's local submit time (earlier microsecond, or the same microsecond with both remainders known and the fill's smaller); a fill is `order_expired` when at or after a GTD expiry, comparing exact (microsecond, ns) pairs when both remainders are known and floor microseconds otherwise (the same microsecond counts as expired). It refuses `overfill`, `limit_violated`, `fill_before_order`, `order_expired`, `order_terminal` and a reused execution ID. `cancel_order(..., command_id=..., initiator=..., bot_id=None)` releases the unfilled remainder; the manual user may cancel any order, a bot only its own. `expire_orders(account, book, as_of=Instant, as_of_remainder_ns=None, command_id=...)` expires open GTD orders with expiry at or before `as_of` by the same rule (`as_of` may not be provably ahead of the injected clock). All writes run one at a time, so a cancel racing a fill leaves exactly one outcome. Retries with the same client order ID or command return the original receipt; a changed payload conflicts.

`order`, `open_orders` and `order_events` read state. Orders persist across restarts. An order's hold can be released only by the executor (`order_hold` otherwise). Open orders block archive (`open_orders`); archived and deleted books refuse order writes (`book_archived`, `book_deleted`); order rows are included in the deletion export. Schema v9; no HTTP route calls these methods; there is no live mode.

## Paper capability status

`PaperProfile.check` reports evidence separately from the effective `reason`. States: `unsupported` (venue or adapter), `not_applicable` (irrelevant to target), `not_exposed` (not queryable), `unknown` (missing, future or inconclusive), `stale` (expired), `denied` (explicit negative) and `granted`. Denial retains the `exchange_restricted` reason. A local veto leaves the evidence granted but makes `available` false. `Unresolved` carries a time-bounded non-grant; raw exchange observations are never grants. Results include observation/expiry and snapshot revision where known. Wrong-scope results disclose neither timestamps nor revision. Catalog membership assumes a complete simulated catalog, not partial live discovery.

`backend/capabilities.py` evaluates simulated, in-memory profiles, not real credentials. Each profile belongs to one venue/account/portfolio/bot/credential reference. Check an exact asset or product and operation at an injected `Instant`. The venue catalog and adapter support are separate from the full grant snapshot. Refresh with an increasing revision; omitted grants become unknown. Evidence applies from observation until (excluding) expiry. Local restrictions survive refresh and can only narrow permissions. `max_units` is the stricter supplied ceiling in action-specific atomic units; absence is not proof of unlimited funds. The caller must enforce limits and risk checks separately. This module never executes actions or schedules discovery.

## Scope and safety

- The active app exposes **public, read-only Coinbase market data**: product catalog, candle REST responses, and a latest-trade ticker WebSocket.
- Paper-domain contracts below are foundations for later milestones; no paper execution service is connected yet.
- `Archived/SDK_Interfaces.py` preserves old `TradeIntentObject`, `AdapterResponse`, `BalanceSnapshot`, `MarketData`, and `OHLCVData` definitions for historical reference only. The entire disconnected source tree is under `Archived/`; none of it is an active app contract. The old `action`-based write example is not a supported execution API. Do not connect the archived authenticated Coinbase adapter as part of M0–2.
- Canonical models use Pydantic v2, reject undeclared fields, and support JSON serialization with `model_dump(mode="json")` / `model_dump_json()`.

## Active public market contracts

### Product catalog

`MarketProduct` matches each entry in `/api/v1/market/products`:

```json
{
  "id": "BTC-USD",
  "base_currency": "BTC",
  "quote_currency": "USD",
  "display_name": "BTC/USD",
  "status": "online"
}
```

The route currently returns only validated online products. Product ID is the Coinbase `BASE-QUOTE` identifier.

### Candles

`MarketCandle` matches a candle object returned in `/api/v1/market/{symbol}/candles`. `time` is Unix epoch **seconds** (UTC); OHLC prices are quote currency per base unit; volume is base-asset quantity. Prices must be finite and positive, volume finite and non-negative, and OHLC bounds must be consistent. The response envelope is `CandleSeries`; `timeframe` belongs to that envelope, not each individual candle.

```json
{
  "exchange": "coinbase",
  "symbol": "BTC-USD",
  "timeframe": "1m",
  "candles": [{"time": 60, "open": 10, "high": 11, "low": 9, "close": 10.5, "volume": 2}]
}
```

### Latest-trade ticker

`MarketTickerEvent` matches the `market.ticker` WebSocket event. This is a latest-trade ticker, **not** a complete candle, order book, or 24-hour ticker:

```json
{
  "type": "market.ticker",
  "data": {
    "exchange": "coinbase",
    "symbol": "BTC-USD",
    "price": 100.25,
    "last_size": 0.01,
    "best_bid": 100.2,
    "best_ask": 100.3,
    "side": "buy",
    "time": "2026-12-07T12:00:00Z",
    "trade_id": 123,
    "sequence": 456
  }
}
```

`time` is the provider trade timestamp; `last_size` is base-asset quantity. Bid/ask, side, trade ID, and sequence may be null when the normalizer cannot supply them.

## Offline exchange evidence

`backend.exchange_evidence.normalize(raw)` accepts the labelled JSON envelopes in `tests/fixtures/exchanges/`. This is not an HTTP route, a generic venue parser, or an authorization mechanism. Only reviewed BTC/USD public mappings and one-minute candle intervals are supported. Keep the source envelope for audit: normalization selects fields, not every native attribute.

`Evidence` separates provider family, topic, provenance, observation instant, optional native instrument, economic pair, cursor, depth limit, snapshot time and topic-specific rows. `storage()` is a candidate SQLite binding for offline round-trip tests only. Money and sizes stay decimal text; source times retain raw tokens and checked microseconds plus nanosecond remainders where representable. A public print is not a fill. Keep native sides, fee units and unknown roles separate. Missing values are not zero or denial. No evidence record grants access.

Candle rows are ascending. `gap_starts_us` gives the first missing interval per internal gap, not proof of page-edge coverage. Kraken's running bar is explicitly open; Coinbase closure is unspecified. A one-sided book is partial evidence; never infer executable size from a missing side. Account examples are not balances for the paper ledger.

## Paper market evidence and venue profiles (internal only; paper simulation only)

`backend/market_evidence.py` turns public evidence into exact, source-labelled contracts; `SQLiteBooks` stores them append-only in journal schema v10. Nothing here opens a network connection, places an order, or adds an HTTP route. There is no live mode. Amounts are decimal text compared as exact fractions; exponents and floats are refused. Times are TIME-05 pairs, `(Instant, remainder_ns)`, where the remainder is `None` when the source is no finer than microseconds. Provider text with 7–9 fraction digits keeps its remainder (Kraken `1797127080.8303792` is microsecond `1797127080830379` plus 200 ns). No contract invents a 0 ns remainder.

- `DepthSnapshot` is one bounded book response: family, native instrument, bids, asks, depth limit, receipt time, source URL, optional source time, optional sequence and optional trade cursor. Each `DepthLevel` is a price, a size and an optional level time. Bids must strictly descend and asks strictly ascend. Crossed, empty, over-limit, non-positive and malformed books are refused. A one-sided book is allowed, but it is explicit. `truncated` means a side reached the depth limit, so more levels may exist. `depth_from_evidence` adapts a normalized public book. Its receipt time is the envelope observation, with an unknown remainder.
- `snapshot.freshness(as_of, as_of_remainder_ns, max_age_us=..., basis=TimeBasis.RECEIPT|SOURCE)` returns `fresh`, `stale`, `future` or `unknown`. There is no default threshold. Fresh means the age is provably at most `max_age_us`. When an unknown remainder makes the boundary ambiguous, the answer is stale. `future` means provably after `as_of`. `unknown` means the chosen basis has no time.
- `walk(snapshot, side, quantity)` walks visible depth exactly in whole base units. It returns filled quantity, cost, levels used, `exhausted`, `truncated` and `impact` (cost minus filled at the best price). Price impact already sits inside `cost`. Never add a separate slippage charge on top of it; profiles have no slippage field. A walk is evidence, not a fill, queue position or execution model.
- `TradeBatch` holds one page of public prints (`TradePrint`: ID, price, size, native side, time pair) with an optional opaque cursor. A cursor is not a timestamp. Numeric IDs are sorted ascending. A batch is refused when it has duplicate IDs or when its times provably contradict its ID order. `id_gaps` lists missing ID ranges inside the page; provider contiguity is unverified. `trades_from_evidence` adapts a normalized public trades page.
- `VenueProfile` is versioned per family and instrument. It holds base, quote, effective time pair, source, status, price/base/quote steps, base/quote/cost minimums, fee currency, fee tiers (`FeeTier`: name, minimum volume, maker rate, taker rate), the applicable tier, `rate_quality`, `rate_source` and product flags. Unknown steps, minimums, tiers and fee currencies stay `None`. Rate quality is tied to its source: `exact` only from `account`, `estimate` from `public_schedule` or `simulated` (a user-configured paper schedule), and `unavailable` from `none` with no schedule. `profile_from_evidence` reads public product rules and leaves fees unavailable unless the caller supplies a labelled schedule. It does not derive Kraken order steps from display precision, so a Kraken base step stays unknown.
- `fee_estimate(profile, notional, liquidity)` applies the tier rate to an already walked notional. It returns no amount, with a reason, for `rates_unavailable`, `unknown_liquidity` (unknown liquidity is never assumed to be taker) and `unknown_tier`. The result keeps the profile's quality label. `conformance(profile, quantity, price)` reports the first violated price increment, base increment, unknown base increment, base minimum, quote minimum or cost minimum.

Store methods:

- `record_depth(snapshot, command_id=...)` refuses a receipt provably earlier than the previous snapshot, and a sequence at or below the highest stored sequence (`out-of-order`). It returns `DepthRecord` with `sequence_gap` set when sequences skip. `latest_depth` reads the latest record back.
- `record_trades(batch, command_id=...)` refuses a non-empty numeric batch entirely at or below the stored high-water ID (`out-of-order`). A stored ID with different content is refused (`conflicting trade replay`). It returns `TradeRecord` with new and overlap counts and `gap`, the missing ID range after the previous high-water mark. `trade_state` returns the highest ID and the latest cursor.
- `record_profile(profile, command_id=...)` needs the next version number and an effective time no earlier than its predecessor's. It refuses `account` or `exact` rates, because no authenticated access exists. The schema also allows only `estimate` and `unavailable`.
- `profile_at(family, instrument, at, at_remainder_ns)` returns the latest version in effect under TIME-05 floor-microsecond rules.

Market evidence is global, not per book, and archives and deletions never touch it. Market command IDs share one namespace across the market tables. Identical retries return the original record, and a changed payload conflicts. Upgrading v9 to v10 is one atomic step. A damaged v9 journal raises an error and stays at v9.


## Paper fill simulation (internal only; paper simulation only)

`backend/fill_model.py` defines a pure fill-model contract; `backend/fill_store.py` applies its proposals in journal schema v11. Nothing here opens a network connection, reads credentials, places an exchange order or adds an HTTP route. There is no live mode. All amounts are exact integers or fractions; floats are refused. Times are TIME-05 pairs, and an unknown nanosecond remainder is never treated as 0 ns. This is simulation reporting, not tax guidance.

- A model receives a `FillContext`: validated order state (`SimOrder`, including its authoritative sequence), a `MarketView` (one depth snapshot with its channel and reference, persisted public trades, known trade-ID gaps and whether a refill covered them, and the calibrated server-clock offset), the `VenueProfile`, a `SimClock`, the order's `QueueState`, the shared `LiquidityLedger`, a `SimEnvironment` (`performance`, `shadow` or `diagnostic`), the implementation revision, and optional strategy and risk references.
- The model returns a `FillProposal`. It holds an eligibility (`eligible`, `held` or `rejected`), reasons, at most one proposed fill, a residual action (`none`, `rest`, `cancel` or `expire`) with its quantity, the queue state before and after, the liquidity it used, the resulting ledger and a `Provenance` record.
- A proposed fill carries its parts, exact and rounded quote, average price, maker or taker liquidity, and execution time. Quote is rounded against the trader without crossing the limit. The fee comes from the profile schedule and is rounded up. An unknown rate, tier or fee currency leaves the fee unknown (`None`) with a reason; it is never assumed to be taker or 0.
- `Provenance` records the model ID, version, canonical configuration and seed, the environment, strategy and risk references, and the implementation revision. It also records requested and available liquidity, the average price, the measured freshness ages, flags, uncertainty indicators with a confidence label (`observed` or `reduced`), and evidence references.
- `proposal_violation(proposal, order, queue, ledger)` is the substitution contract every model must pass against identical fixtures. It checks for stale order, queue or liquidity state, overfill, limit violations, residual mismatches, missing seeds for stochastic models, and floats.

Default model, `ConservativeQueueModel` (`standard.conservative_queue`, version 1, authoritative):

- **Marketable orders:** marketable limit, market, IOC and FOK quantities walk visible depth through the shared consumed-liquidity ledger. The ledger is keyed by venue, product, side and price. Orders are evaluated in authoritative sequence (`evaluate_batch`), so the first order consumes first. Snapshots are never changed, and a level resets only when its displayed size changes. A FOK that cannot fill completely does not fill at all. IOC and market remainders are cancelled. A quote-sized market buy spends its budget level by level.
- **Resting orders:** a resting GTC or GTD remainder starts behind 100% of the visible same-side quantity at its exact limit price. Its queue advances only on correctly sided prints at that price; cancellations give no credit. The aggressor-side mapping is configured, and an unknown side is skipped and flagged. Only volume beyond the queue fills, and reaching the threshold exactly earns no fill. Prints already credited to an earlier order are not credited again.
- **Trade-through:** a print through the limit is handled by an explicit policy. `fill`, the default, clears the queue and fills at the limit. `clear_queue` clears the queue without filling.
- **Print alignment:** a print counts only if it is strictly after the later of the snapshot time and the order submission time. When the snapshot carries a numeric trade cursor, print IDs decide instead of times. Prints inside the clock-uncertainty band are skipped and flagged.
- **Trade-ID gaps:** prints with a gap are used and the fill is tagged `evidence_gap` once a refill covered the gap. Otherwise the order is held (`evidence_gap_unrefilled`). Marketable fills, which do not use prints, are not held.
- **Freshness (two gates):** gate 1 checks local receipt age, using monotonic time when available. WebSocket depth is stale after 2.5 s; REST depth is stale after 1.0 s for Coinbase and 3.0 s for Kraken. An unknown remainder fails closed. Gate 2 checks the exchange source time against receipt corrected by the server offset. It warns at 500 ms (WebSocket) or 750 ms (REST) and holds at 2 s or 3 s, in either direction. Stale or future evidence holds the order. Only observed latency is implemented.
- **Venue rules:** a fresh order is checked against price and base increments, the minimum base size and, for limits, the notional minimum. The notional check is flagged `exchange_documented` and `advanced_unverified`. Quote-sized market buys are checked against the quote minimum and quote step. A violation rejects the order with its reason.
- GTD expiry follows TIME-05.

`ComparativeAnchoredQueue(fraction)` (`comparative.anchored_queue`, for example 4/5 or 3/5) and `PriceCrossingReference` (`reference.price_crossing`) are not authoritative. Their proposals are for shadow or diagnostic comparison only.

Store methods:

- `sim_order(account, book, client)`, `sim_queue(account, client)` and `sim_ledger()` read model inputs from the journal. `sim_evaluations(account, client)` reads back stored provenance.
- `apply_simulation(account, book, proposal, command_id=...)` accepts only `performance` proposals from an authoritative model; anything else raises `diagnostic_isolation`. It re-validates the proposal against the current order, queue and ledger (`stale_order_state`, `stale_queue_state` or `stale_liquidity`), and bot orders need a strategy reference. In one transaction it applies the fill through the EX-01 executor (release, trade with fee, and re-hold of the remainder), then any cancel or expiry with its reason. It also appends the liquidity consumption and the evaluation with its queue state and provenance. Held evaluations are recorded without changing the order. Identical retries return the original receipt, and a changed payload conflicts. Two proposals computed from the same ledger cannot both consume the same liquidity.
- Order submission still accepts only GTC and GTD limit orders. Market, IOC and FOK orders run in the model, but the executor does not yet accept them; that needs EX-04's reservation design.

Schema v11 widens the venue-profile rate-source check to allow `simulated`. Account and exact rates are still refused. It also adds the append-only `sim_evaluations` table, which is per book, archived-book guarded, exported with an archived book and deleted with it, and the global `sim_liquidity` ledger. Upgrading v10 to v11 is one atomic step, and a damaged v10 journal raises an error and stays at v10. `market_evidence.COINBASE_US_INTRO` is the Coinbase Advanced US entry spot tier (0.50% maker, 0.90% taker), published on 2026-09-16 (`COINBASE_US_INTRO_SOURCE`). It is a public-schedule estimate, never an account rate.

## Paper-trading domain contracts (not yet wired)

### Strategy signal

`StrategySignal` describes a strategy result before risk evaluation. Canonical names are `side` (`BUY`, `SELL`, or `HOLD`) and `entry_price`; `action` and `entry_px` are not accepted. `entry_price` is quote currency per base unit and may be absent until a strategy provides it.

### Risk evaluation

`RiskEvaluationRequest` carries a candidate, quote currency, paper equity, a reference price/time, a required stop for BUY entries, and an optional requested quantity in base-asset units. `RiskPolicy` and `RiskEvaluationContext` must be supplied explicitly; they contain the allowed products, sizing/exposure/cost limits, open-position counts, cash/exposure totals, and venue quantity rules. No policy instance or hidden account balance is installed by default.

The proposed test policy uses 0.40% entry/exit fees, 0.05% entry slippage, and 0.10% stop slippage; these are explicit configuration inputs, not service defaults or proven-optimal values. Some sizing examples use assumed `$1.00` entry and `$0.90` stop fixtures only. The caller supplies all account aggregates rather than a portfolio service computing them: `portfolio_equity` is USD cash plus holdings marked at bid (cold storage excluded), `current_symbol_exposure` and `total_exposure` include held notional and pending buys plus their fees, and the open-position counts include pending entries. `reference_price` must be the current ask for a market BUY or the limit price for a limit BUY (current bid for a SELL); `quote_time` timestamps that quote. The cash cap includes estimated entry fee and slippage. These are caller/input responsibilities, not hidden defaults or independently cross-checked against a ledger by the pure evaluator.

`backend.risk.evaluate_risk` is a pure, deterministic evaluator. BUY sizing uses the configured fraction of explicit equity, stop distance plus entry/exit fees and slippage, per-position/total exposure caps, available cash, any requested-quantity cap, and venue-step rounding. SELL exits use only supplied unreserved holdings and bypass entry limits. Quotes older than the policy's maximum age, unsupported products/currencies, missing/invalid stop inputs, open positions, and below-minimum quantities return reason codes. Decimal risk fields serialize as JSON strings to preserve precision.

The tested XRP-USD values (3% risk, 25% per-position, 50% total exposure, 1 position/strategy, 2/account, 5-second quote age, 3x cost floor) are proposed test policy, not proven-optimal values or implicit production defaults. The evaluator does not reserve funds, reject duplicate order IDs, mutate the paper ledger, or log equity/PnL/peak metrics. Atomic reservation, idempotency, and telemetry belong to the later stateful paper ledger/execution layer. Daily-loss/drawdown limits remain disabled.

### Paper portfolio

`PaperPortfolioSnapshot.mode` is always `paper`; a `live` value is rejected. `PaperBalance.available` and `.locked` are denominated in `.asset`. `PaperPosition.base_quantity` is in the symbol's base asset; entry/mark prices and unrealized PnL are in its quote asset. Total equity may be unknown; if supplied it is denominated in `valuation_currency`. No starting balance, fee schedule, or valuation method is implied.

## Canonical naming and units

- Use `side`, not `action`, for strategy direction.
- Use `entry_price`, not `entry_px`.
- Use `requested_quantity` / `approved_quantity` for risk sizing and `base_quantity` for a paper position. All are base-asset units.
- Prices are quote currency per base unit. Equity and total-equity amounts use the explicitly named quote/valuation currency.
- Active candle timestamps are seconds; the legacy `timestamp_ms` fields are not used by active market routes.

## Legacy compatibility boundary

The old schema module and other disconnected prototypes are preserved under `Archived/` for historical reference; they are not import dependencies of active runtime code. `contracts.py` is the only canonical schema module for new work. The archived names and fields must not be used as new service contracts. Any later execution work requires a separately approved design and a server-enforced paper/live boundary; the archived sources do not authorize exchange writes or credential handling.
