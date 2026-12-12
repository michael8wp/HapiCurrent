# Agent Instructions — HapiCurrent

These instructions apply to work inside this repository. The user's current request takes precedence; check the active source and tests rather than treating plans or comments as runtime truth.

## Resume checklist

1. Read `README.md`, `WORKSPACE_GUIDE.md`, and `BUILD_PLAN_CURRENT.md` before substantial work.
2. `BUILD_PLAN_CURRENT.md` is the canonical current backlog. `BUILD_PLAN.md` and `BUILD_PLAN_PH2.md` are preserved historical design references; their checkboxes and baseline claims may be stale.
3. Before editing, inspect `git status --short --branch`, the exact source modules, relevant tests, and any existing local changes. Do not assume a clean worktree or commit work unless the user asks.
4. Trace the active path from `run.py` and the router to the relevant backend service and frontend page. A file or plan item is not evidence that a feature is connected.

## Safety and product boundaries

- Coinbase market-data access is public and read-only. Do not add authenticated exchange access, account credentials, exchange writes, orders, transfers, withdrawals, or a LIVE mode without explicit owner approval and the decision gates in `BUILD_PLAN_CURRENT.md`.
- The app currently has no authentication, account ownership, credential vault, persisted paper ledger, simulated fills, or bot lifecycle. Do not describe the strategy preview or empty paper snapshot as paper trading.
- Use explicit domain inputs. Never fabricate balances, seed capital, risk defaults, fill rules, fee/slippage assumptions, account ownership, or secret-storage behavior.
- Treat process environment variables as configuration, not durable secret storage. Never put secrets in browser storage or distributable project files.
- Keep the development server bound to `127.0.0.1`. For authorized private remote development, use Tailscale Serve to proxy loopback; do not bind to all interfaces or enable Funnel without explicit authorization.
- `Archived/` is local historical reference and Git-ignored. Do not import its legacy adapters or connect its write-capable exchange code to the active app.

## Implementation and verification

- Follow test-first development for behavior changes: add a focused failing regression test, run it to confirm the expected failure, make the smallest fix, then run the focused test and full suite.
- Python tests use standard-library `unittest`; do not assume pytest. Run from the repository root:
  - `.venv/Scripts/python.exe -m unittest discover -s tests -v`
  - `.venv/Scripts/python.exe -m compileall -q run.py contracts.py backend tests`
  - For changed frontend modules, `node --check <path>`.
- Frontend pages follow the `render` / `mount` / `unmount` lifecycle. Abort page-owned fetches and release subscriptions, observers, and listeners on unmount.
- Keep historical candles distinct from live ticker events. The live ticker updates the latest-price strip; it does not reconstruct OHLC candles.
- For browser verification after a frontend/server edit, use a fresh cache-disabled document, wait for async terminal states, capture console errors, and verify the selected product plus resulting history/feed event. Report browser/provider smoke separately from deterministic tests.
- Update `BUILD_PLAN_CURRENT.md` only after its acceptance criteria are verified. Keep README orientation concise; do not copy the full backlog into README.

## Local Git identity

The repository-local author identity may be unset. `setup_git_identity.ps1` interactively asks for `user.name` and `user.email`, writes them to this repository only, and does not stage, commit, or push. Never invent the user's identity or change global Git configuration on their behalf.
