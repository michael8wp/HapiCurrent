"""One-off probe: does Coinbase deduplicate a resubmitted client_order_id?

This script is not part of the app runtime. Run it by hand from the repository root.

Dry run (default): prints the exact requests the probe would send and touches nothing.
It needs no credentials and no SDK. The best bid is a placeholder unless --best-bid is given.

    .venv\Scripts\python.exe tools\coinbase_dedup_probe.py

Live mode (only the account owner runs this): needs --live, a typed confirmation, and a path to
a Coinbase CDP API key JSON file passed with --key-file. There is no default key path, and key
contents are never printed or logged. Live mode needs the official SDK in a separate environment:

    python -m venv .venv-coinbase
    .venv-coinbase\Scripts\python.exe -m pip install coinbase-advanced-py

Live flow on XRP-USD:
  1. read the product increments and the best bid (public market data);
  2. place a post-only limit_limit_gtc BUY of about $1 at 50% of the best bid, so it cannot fill;
  3. resubmit the same request with the SAME client_order_id and record success, the returned
     order_id and any failure reason (--drop-first-response discards the first response first,
     simulating a crash; --resubmit-after SECONDS waits before the resubmit);
  4. list all orders for the product since just before the submit, page by page, and use
     backend.coinbase_reconcile to check how many orders carry the client_order_id;
  5. always cancel every order found for the client_order_id (and any order_id the submits
     returned) in a finally block, then verify each is CANCELLED.
Results go to a local JSON log in the repository root: coinbase_dedup_probe_<UTC time>.json.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from decimal import ROUND_DOWN, ROUND_UP, Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from backend.coinbase_reconcile import SubmittedOrder, reconcile  # noqa: E402

PRODUCT = "XRP-USD"
PUBLIC_API = "https://api.coinbase.com/api/v3/brokerage/market"
CONFIRM_PHRASE = "PLACE LIVE ORDER"
PLACEHOLDER_BID = Decimal("1.0000")
MAX_QUOTE = Decimal("5")  # hard ceiling for this probe, whatever is requested


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso(t: datetime) -> str:
    return t.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def public_get(path: str) -> dict:
    """Unauthenticated public market-data read."""
    request = urllib.request.Request(PUBLIC_API + path, headers={"User-Agent": "hapicurrent-probe"})
    with urllib.request.urlopen(request, timeout=15) as response:
        return json.loads(response.read().decode("utf-8"), parse_float=Decimal)


def plan_order(best_bid: Decimal, quote: Decimal, price_fraction: Decimal, base_increment: Decimal,
               quote_increment: Decimal, quote_min: Decimal, base_min: Decimal) -> dict:
    price = (best_bid * price_fraction / quote_increment).to_integral_value(ROUND_DOWN) * quote_increment
    if price <= 0:
        raise SystemExit("computed limit price is not positive")
    base = (quote / price / base_increment).to_integral_value(ROUND_UP) * base_increment
    if base < base_min:
        base = base_min
    total = base * price
    if total < quote_min:
        base = (quote_min / price / base_increment).to_integral_value(ROUND_UP) * base_increment
        total = base * price
    if total > MAX_QUOTE:
        raise SystemExit(f"order total {total} exceeds the probe ceiling of {MAX_QUOTE}")
    return {"limit_price": format(price, "f"), "base_size": format(base, "f"), "quote_total": format(total, "f")}


def create_body(client_order_id: str, plan: dict) -> dict:
    return {
        "client_order_id": client_order_id,
        "product_id": PRODUCT,
        "side": "BUY",
        "order_configuration": {"limit_limit_gtc": {
            "base_size": plan["base_size"], "limit_price": plan["limit_price"], "post_only": True}},
    }


def as_dict(response) -> dict:
    if isinstance(response, dict):
        return response
    if hasattr(response, "to_dict"):
        return response.to_dict()
    return json.loads(json.dumps(response, default=lambda o: getattr(o, "__dict__", str(o))))


def describe_submit(response) -> dict:
    body = as_dict(response)
    success_response = body.get("success_response") or {}
    error_response = body.get("error_response") or {}
    return {
        "success": body.get("success"),
        "order_id": success_response.get("order_id") or body.get("order_id"),
        "returned_client_order_id": success_response.get("client_order_id"),
        "failure_reason": body.get("failure_reason"),
        "error_response": error_response or None,
        "raw": body,
    }


def dry_run(args) -> int:
    bid = Decimal(args.best_bid) if args.best_bid else PLACEHOLDER_BID
    plan = plan_order(bid, Decimal(args.quote), Decimal(args.price_fraction), Decimal("0.000001"),
                      Decimal("0.0001"), Decimal("1"), Decimal("0.000001"))
    cid = args.client_order_id or "hc-probe-<uuid4 generated at run time>"
    body = create_body(cid, plan)
    steps = [
        {"step": "product", "request": f"GET {PUBLIC_API}/products/{PRODUCT} (public)"},
        {"step": "best_bid", "request": f"GET {PUBLIC_API}/product_book?product_id={PRODUCT}&limit=1 (public)",
         "best_bid_used": format(bid, "f"), "source": "argument" if args.best_bid else "placeholder"},
        {"step": "first_submit", "request": "POST /api/v3/brokerage/orders", "body": body,
         "drop_response": args.drop_first_response},
        {"step": "resubmit", "request": "POST /api/v3/brokerage/orders", "body": body,
         "wait_seconds_before": args.resubmit_after},
        {"step": "list_orders", "request": "GET /api/v3/brokerage/orders/historical/batch",
         "params": {"product_ids": [PRODUCT], "start_date": "<submit time minus 5 minutes>", "limit": 250},
         "note": "follow cursor until has_next is false, then reconcile on client_order_id"},
        {"step": "cleanup (finally)", "request": "POST /api/v3/brokerage/orders/batch_cancel",
         "body": {"order_ids": ["<order ids found>"]},
         "verify": "GET /api/v3/brokerage/orders/historical/{order_id} shows status CANCELLED"},
    ]
    print("DRY RUN: nothing is sent, no credentials are read.")
    print(json.dumps({"mode": "dry_run", "product": PRODUCT, "plan": plan, "steps": steps}, indent=2))
    return 0


class LiveClient:
    def __init__(self, key_file: str):
        try:
            from coinbase.rest import RESTClient
        except ImportError:
            raise SystemExit("coinbase-advanced-py is not installed in this Python. Install it in a separate "
                             "environment, not the app .venv: python -m venv .venv-coinbase && "
                             ".venv-coinbase\Scripts\python.exe -m pip install coinbase-advanced-py")
        path = Path(key_file)
        if not path.is_file():
            raise SystemExit("key file not found at the path given with --key-file")
        self.client = RESTClient(key_file=str(path))

    def create(self, body: dict):
        cfg = body["order_configuration"]["limit_limit_gtc"]
        try:
            return self.client.create_order(
                client_order_id=body["client_order_id"], product_id=body["product_id"], side=body["side"],
                order_configuration={"limit_limit_gtc": cfg})
        except Exception as error:  # HTTP error responses: keep status and body, never credentials
            detail = {"exception": type(error).__name__}
            response = getattr(error, "response", None)
            if response is not None:
                detail["http_status"] = getattr(response, "status_code", None)
                try:
                    detail["body"] = response.json()
                except Exception:
                    detail["body"] = str(getattr(response, "text", ""))[:2000]
            return {"success": None, "transport_error": detail}

    def list_page(self, start: datetime):
        def fetch(cursor):
            params = {"product_ids": [PRODUCT], "start_date": iso(start), "limit": 250}
            if cursor:
                params["cursor"] = cursor
            return as_dict(self.client.list_orders(**params))
        return fetch

    def get_order(self, order_id: str) -> dict:
        return as_dict(self.client.get_order(order_id))

    def cancel(self, order_ids: list[str]) -> dict:
        return as_dict(self.client.cancel_orders(order_ids=order_ids))


def live_run(args) -> int:
    if not args.key_file:
        raise SystemExit("--live requires --key-file PATH to your Coinbase CDP API key JSON file")
    print(f"LIVE MODE places real orders on {PRODUCT} (about ${args.quote}, post-only, far below market).")
    typed = input(f'Type "{CONFIRM_PHRASE}" to continue: ').strip()
    if typed != CONFIRM_PHRASE:
        print("Confirmation did not match. Nothing was sent.")
        return 1
    live = LiveClient(args.key_file)
    log: dict = {"mode": "live", "product": PRODUCT, "started_at": iso(utc_now()), "events": []}
    cid = args.client_order_id or f"hc-probe-{uuid.uuid4()}"
    log["client_order_id"] = cid
    known_ids: set[str] = set()
    log_path = ROOT / f"coinbase_dedup_probe_{utc_now().strftime('%Y%m%dT%H%M%SZ')}.json"
    try:
        product = public_get(f"/products/{PRODUCT}")
        book = public_get(f"/product_book?product_id={PRODUCT}&limit=1")
        bid = Decimal(str(book["pricebook"]["bids"][0]["price"]))
        plan = plan_order(bid, Decimal(args.quote), Decimal(args.price_fraction),
                          Decimal(product["base_increment"]), Decimal(product["quote_increment"]),
                          Decimal(product["quote_min_size"]), Decimal(product["base_min_size"]))
        log.update({"best_bid": format(bid, "f"), "plan": plan})
        body = create_body(cid, plan)
        log["request_body"] = body
        submitted_at = utc_now()
        log["submitted_at"] = iso(submitted_at)

        first = describe_submit(live.create(body))
        if first.get("order_id"):
            known_ids.add(first["order_id"])
        if args.drop_first_response:
            log["events"].append({"step": "first_submit", "response_dropped": True,
                                  "note": "response discarded to simulate a crash"})
            log["first_submit_dropped_record"] = first  # kept in the log only for later comparison
        else:
            log["events"].append({"step": "first_submit", **first})

        if args.resubmit_after:
            time.sleep(args.resubmit_after)
        log["resubmitted_at"] = iso(utc_now())
        second = describe_submit(live.create(body))
        if second.get("order_id"):
            known_ids.add(second["order_id"])
        log["events"].append({"step": "resubmit", **second})
        log["resubmit_same_order_id"] = (bool(first.get("order_id")) and first.get("order_id") == second.get("order_id"))

        time.sleep(2)
        submitted = SubmittedOrder(client_order_id=cid, product_id=PRODUCT, side="BUY", submitted_at=submitted_at,
                                   base_size=plan["base_size"])
        result = reconcile(submitted, live.list_page(submitted_at - timedelta(minutes=5)))
        log["reconcile"] = result.summary()
        for order in result.exact_matches:
            if order.get("order_id"):
                known_ids.add(order["order_id"])
    except Exception as error:
        log["error"] = f"{type(error).__name__}: {error}"
    finally:
        cleanup = {"known_order_ids": sorted(known_ids)}
        try:
            if known_ids:
                cleanup["cancel_response"] = live.cancel(sorted(known_ids))
                time.sleep(2)
                statuses = {}
                for order_id in sorted(known_ids):
                    got = live.get_order(order_id).get("order") or {}
                    statuses[order_id] = got.get("status")
                cleanup["statuses_after_cancel"] = statuses
                cleanup["all_cancelled"] = all(s == "CANCELLED" for s in statuses.values())
            else:
                cleanup["note"] = "no order id known; check the account's open orders by hand"
        except Exception as error:
            cleanup["error"] = f"{type(error).__name__}: {error}"
            cleanup["note"] = "cancel or verify failed; check the account's open orders by hand"
        log["cleanup"] = cleanup
        log["finished_at"] = iso(utc_now())
        log_path.write_text(json.dumps(log, indent=2, default=str) + "\n", encoding="utf-8", newline="\n")
        print(json.dumps({k: log.get(k) for k in ("client_order_id", "resubmit_same_order_id", "reconcile", "cleanup",
                                                   "error")}, indent=2, default=str))
        print(f"Log written to {log_path}")
    return 0 if log.get("cleanup", {}).get("all_cancelled") else 2


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Coinbase client_order_id dedup probe (dry run by default).")
    parser.add_argument("--live", action="store_true", help="place real orders (account owner only)")
    parser.add_argument("--key-file", help="path to your Coinbase CDP API key JSON file (live mode only)")
    parser.add_argument("--client-order-id", help="use a fixed client_order_id instead of a new uuid4")
    parser.add_argument("--quote", default="1.00", help="approximate order total in USD (default 1.00)")
    parser.add_argument("--price-fraction", default="0.5", help="limit price as a fraction of best bid (default 0.5)")
    parser.add_argument("--best-bid", help="dry run only: best bid to plan with (default placeholder)")
    parser.add_argument("--drop-first-response", action="store_true", help="discard the first submit response")
    parser.add_argument("--resubmit-after", type=float, default=0.0, help="seconds to wait before resubmitting")
    args = parser.parse_args(argv)
    if Decimal(args.quote) <= 0 or not (Decimal("0") < Decimal(args.price_fraction) < Decimal("0.9")):
        raise SystemExit("quote must be positive and price fraction between 0 and 0.9")
    if args.resubmit_after < 0:
        raise SystemExit("--resubmit-after must be >= 0")
    return live_run(args) if args.live else dry_run(args)


if __name__ == "__main__":
    raise SystemExit(main())
