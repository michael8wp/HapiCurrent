"""Offline, source-labelled observations. No API client, authorization or ledger writes."""

import json
import re
from dataclasses import dataclass
from decimal import Decimal
from urllib.parse import parse_qs, urlsplit

from backend.source_time import SourceTime
from backend.time_us import Instant

CB = "coinbase_advanced_trade"
KR = "kraken_spot"
# Only reviewed spot mappings. Never infer asset equivalence by stripping prefixes.
_MARKETS = {CB: ("BTC-USD", "BTC", "USD"), KR: ("XXBTZUSD", "XXBT", "ZUSD")}
_CB_PRODUCT = "/api/v3/brokerage/market/products/BTC-USD"
_PUBLIC = {
    CB: ("api.coinbase.com", {
        _CB_PRODUCT: "product", _CB_PRODUCT + "/ticker": "trades",
        _CB_PRODUCT + "/candles": "candles", "/api/v3/brokerage/market/product_book": "book",
    }),
    KR: ("api.kraken.com", {
        "/0/public/AssetPairs": "product", "/0/public/Depth": "book",
        "/0/public/Trades": "trades", "/0/public/OHLC": "candles",
    }),
}


@dataclass(frozen=True, slots=True)
class Evidence:
    family: str
    kind: str
    source: str
    observed: Instant
    topic: str
    rows: tuple[dict, ...]
    instrument: str | None = None
    pair: tuple[str, str] | None = None
    cursor: str | None = None
    example_path: str | None = None
    depth_limit: int | None = None
    snapshot_time: dict | None = None

    @property
    def gap_starts_us(self) -> tuple[str, ...]:
        """First missing minute in each internal gap; no claim about page edges."""
        if self.topic != "candles":
            return ()
        starts = [int(r["start_us"]) for r in self.rows]
        return tuple(str(a + 60_000_000) for a, b in zip(starts, starts[1:]) if b - a > 60_000_000)

    def storage(self) -> tuple:
        """Candidate observation columns, not a journal insert or schema commitment."""
        def encode(value):
            return json.dumps(value, allow_nan=False, sort_keys=True, separators=(",", ":"))

        return (self.family, self.kind, self.topic, self.source, self.example_path,
                self.observed.unix_us, self.instrument, encode(self.pair), self.cursor,
                self.depth_limit, encode(self.snapshot_time), encode(self.rows))


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _reject_constant(value):
    raise ValueError("nonfinite JSON number")


def _text(value):
    if type(value) is not str or not value or value.strip() != value:
        raise ValueError("invalid identifier")
    return value


def _flag(value):
    if type(value) is not bool:
        raise ValueError("expected boolean")
    return value


def _amount(value, *, positive=False):
    if type(value) not in (int, str):
        raise ValueError("expected exact decimal")
    token = str(value)
    if not re.fullmatch(r"-?[0-9]{1,128}(?:\.[0-9]{1,128})?", token):
        raise ValueError("invalid decimal")
    if positive and Decimal(token) <= 0:
        raise ValueError("expected positive amount")
    return token


def _positive(value):
    return _amount(value, positive=True)


def _minimum(value, maximum=None):
    token = _amount(value)
    if Decimal(token) < 0 or (maximum is not None and Decimal(token) > Decimal(_positive(maximum))):
        raise ValueError("invalid product bounds")
    return token


def _product(family, data):
    native, base, quote = _MARKETS[family]
    if family == CB:
        if (data["product_id"], data["base_currency_id"], data["quote_currency_id"],
                data["product_type"]) != (native, base, quote, "SPOT"):
            raise ValueError("unexpected spot product")
        flags = ("is_disabled", "trading_disabled", "view_only", "cancel_only",
                 "limit_only", "post_only", "auction_mode")
        return dict(status=_text(data["status"]), price_step=_positive(data["price_increment"]),
                    base_step=_positive(data["base_increment"]), quote_step=_positive(data["quote_increment"]),
                    minimum_base=_minimum(data["base_min_size"], data["base_max_size"]),
                    minimum_quote=_minimum(data["quote_min_size"], data["quote_max_size"]),
                    maximum_base=_positive(data["base_max_size"]), maximum_quote=_positive(data["quote_max_size"]),
                    flags={f: _flag(data[f]) if f in data else None for f in flags})
    row = data[native]
    if (set(data) != {native} or (row["base"], row["quote"], row["altname"], row["wsname"]) !=
            (base, quote, "XBTUSD", "XBT/USD")):
        raise ValueError("unexpected Kraken mapping")
    if (row.get("aclass_base") != "currency" or row.get("aclass_quote") != "currency"
            or row.get("lot") != "unit" or type(row.get("lot_multiplier")) is not int
            or row["lot_multiplier"] != 1):
        raise ValueError("unsupported Kraken spot lot mapping")
    if type(row["lot_decimals"]) is not int or row["lot_decimals"] < 0:
        raise ValueError("invalid lot precision")
    return dict(status=_text(row["status"]), price_step=_positive(row["tick_size"]),
                aliases=[row["altname"], row["wsname"]], minimum_base=_minimum(row["ordermin"]),
                minimum_cost=_minimum(row["costmin"]), lot_decimals=row["lot_decimals"])


def _time(source):
    sample = source.sample
    return dict(**source.to_wire(), unix_us=sample.instant.to_wire() if sample else None,
                remainder_ns=sample.remainder_ns if sample else None)


def _array(value):
    if not isinstance(value, list):
        raise ValueError("expected array")
    return value


def _integer(value):
    if type(value) not in (int, str) or not re.fullmatch(r"0|[1-9][0-9]*", str(value)):
        raise ValueError("invalid unsigned integer")
    return int(value)


def _book(family, data, query):
    cb = family == CB
    limits = query["limit" if cb else "count"]
    if len(limits) != 1 or not (limit := _integer(limits[0])):
        raise ValueError("invalid depth limit")
    if cb:
        book = data["pricebook"]
        if query.get("product_id") != ["BTC-USD"] or book["product_id"] != "BTC-USD":
            raise ValueError("book product mismatch")
        stamp = _time(SourceTime.utc(book["time"])) if book.get("time") is not None else None
    else:
        book = data["XXBTZUSD"]
        stamp = None
    rows = []
    for side in ("bid", "ask"):
        levels = _array(book[side + "s"])
        if len(levels) > limit:
            raise ValueError("excess depth")
        for level in levels:
            if cb:
                price, size, when = level["price"], level["size"], None
            else:
                price, size, seconds = _array(level)
                when = _time(SourceTime.seconds(str(seconds)))
            rows.append(dict(side=side, price=_positive(price), size=_positive(size), level_time=when))
    return tuple(rows), dict(depth_limit=limit, snapshot_time=stamp)


def _print(family, row):
    if family == CB:
        if row["product_id"] != "BTC-USD":
            raise ValueError("trade product mismatch")
        price, size, side = row["price"], row["size"], row["side"]
        stamp, key = SourceTime.utc(row["time"]), _text(row["trade_id"])
    else:
        price, size, seconds, side, _, _, trade_id = _array(row)
        stamp, key = SourceTime.seconds(str(seconds)), str(_integer(trade_id))
    return dict(trade_id=key, native_side=_text(side), price=_positive(price),
                size=_positive(size), time=_time(stamp))


def _candles(family, data, query, env):
    cb = family == CB
    if (query.get("granularity") != ["ONE_MINUTE"] if cb else query.get("interval") != ["1"]):
        raise ValueError("expected one-minute bars")
    bars = _array(data["candles"] if cb else data["XXBTZUSD"])
    if not cb and bars and env.get("uncommitted_start_s", bars[-1][0]) != bars[-1][0]:
        raise ValueError("inconsistent running candle")
    for index, bar in enumerate(bars):
        if cb:
            start, op, hi, lo, close, volume = (bar[k] for k in ("start", "open", "high", "low", "close", "volume"))
        else:
            start, op, hi, lo, close, _, volume, _ = _array(bar)
        seconds = _integer(start)
        if seconds % 60 or Decimal(_amount(volume)) < 0:
            raise ValueError("invalid candle")
        low, high = Decimal(_positive(lo)), Decimal(_positive(hi))
        if not all(low <= Decimal(_positive(v)) <= high for v in (op, close)):
            raise ValueError("inconsistent candle range")
        yield dict(start_us=Instant.from_seconds(seconds).to_wire(), interval_s=60,
                   open=_positive(op), high=_positive(hi), low=_positive(lo), close=_positive(close),
                   volume=_amount(volume), closed=None if cb else index < len(bars) - 1)


def _optional(value, convert=_amount):
    return None if value is None else convert(value)


def _balances(family, data):
    if family == CB:
        for account in _array(data["accounts"]):
            asset = _text(account["currency"])
            amounts = {}
            for field in ("available_balance", "hold"):
                item = account.get(field)
                if item is not None and item["currency"] != asset:
                    raise ValueError("mismatched balance currency")
                amounts[field] = None if item is None else _amount(item["value"])
            yield dict(asset=asset, account_id=_text(account["uuid"]),
                       portfolio_id=_optional(account.get("retail_portfolio_id"), _text),
                       available=amounts["available_balance"], held=amounts["hold"],
                       balance=None, credit=None, credit_used=None)
    else:
        for asset, wallet in data.items():
            yield dict(asset=_text(asset), account_id=None, portfolio_id=None, available=None,
                       balance=_amount(wallet["balance"]), held=_optional(wallet.get("hold_trade")),
                       credit=_optional(wallet.get("credit")), credit_used=_optional(wallet.get("credit_used")))


def _fills(family, data):
    cb = family == CB
    records = ((r["entry_id"], r) for r in _array(data["fills"])) if cb else data["trades"].items()
    seen = set()
    for key, row in records:
        native = _text(row["product_id" if cb else "pair"])
        scope = _optional(row.get("retail_portfolio_id"), _text) if cb else None
        identity = (scope, native, _text(key))
        if identity in seen:
            raise ValueError("duplicate execution in page")
        seen.add(identity)
        if cb:
            stamp = SourceTime.utc(row["trade_time"])
            role = {"MAKER": "maker", "TAKER": "taker"}.get(row.get("liquidity_indicator"))
            unit = "quote" if _flag(row["size_in_quote"]) else "base"
        else:
            stamp = SourceTime.seconds(str(row["time"]))
            role = None if row.get("maker") is None else ("maker" if _flag(row["maker"]) else "taker")
            unit = "base"
        yield dict(instrument=native, portfolio_id=scope, execution_id=key,
                   order_id=_text(row["order_id" if cb else "ordertxid"]),
                   trade_id=_text(row["trade_id"]) if cb else str(_integer(row["trade_id"])),
                   native_side=_text(row["side" if cb else "type"]), time=_time(stamp),
                   price=_positive(row["price"]), size=_positive(row["size" if cb else "vol"]),
                   size_unit=unit, liquidity=role, fee_asset=None,
                   fee=_optional(row.get("commission" if cb else "fee")))


def _example(family, kind, source, observed, path, data):
    cursor = None
    if family == CB and kind == "sandbox_mock" and path is None:
        topic = {"https://api-sandbox.coinbase.com/api/v3/brokerage/accounts": "balances",
                 "https://api-sandbox.coinbase.com/api/v3/brokerage/orders/historical/fills": "fills"}[source]
        cursor = _optional(data.get("cursor") or None, _text)
    elif (family == KR and kind == "documentation_example" and
          source == "https://docs.kraken.com/openapi/spot-rest.yaml"):
        topic = {"/private/BalanceEx": "balances", "/private/TradesHistory": "fills",
                 "/private/GetApiKeyInfo": "permissions"}[path]
    else:
        raise ValueError("unsupported example provenance")
    if topic == "permissions":
        names = data.get("permissions")
        rows = (dict(native_permissions=None if names is None else [_text(n) for n in _array(names)]),)
    elif topic == "balances":
        rows = tuple(_balances(family, data))
    else:
        rows = tuple(_fills(family, data))
    return Evidence(family, kind, source, observed, topic, rows, cursor=cursor, example_path=path)


def normalize(raw: str) -> Evidence:
    """Decode a reviewed fixture envelope. Metadata is not proof of authenticity."""
    try:
        env = json.loads(raw, parse_float=str, parse_constant=_reject_constant, object_pairs_hook=_unique)
        family, kind, source = env["family"], env["kind"], env["source"]
        observed = Instant.from_wire(env["observed_us"])
        url = urlsplit(source)
        if url.scheme != "https" or url.fragment:
            raise ValueError("unexpected source")
        query = parse_qs(url.query, keep_blank_values=True, strict_parsing=True)
        data = env["payload"]
        if family == KR:
            if data["error"] != []:
                raise ValueError("Kraken error response")
            data = data["result"]
        if kind != "public_observation":
            return _example(family, kind, source, observed, env.get("example_path"), data)
        host, routes = _PUBLIC[family]
        if url.netloc != host or "example_path" in env:
            raise ValueError("unexpected provenance")
        topic = routes[url.path]
        fields = {
            (CB, "product"): set(), (CB, "book"): {"product_id", "limit"},
            (CB, "trades"): {"limit"}, (CB, "candles"): {"start", "end", "granularity"},
            (KR, "product"): {"pair"}, (KR, "book"): {"pair", "count"},
            (KR, "trades"): {"pair", "count"}, (KR, "candles"): {"pair", "interval", "since"},
        }
        if set(query) != fields[family, topic] or any(len(v) != 1 for v in query.values()):
            raise ValueError("unexpected request fields")
        for field in query.keys() & {"limit", "count", "start", "end", "since"}:
            _integer(query[field][0])
        if family == KR and query.get("pair") != ["XBTUSD"]:
            raise ValueError("unexpected request pair")
        native = _MARKETS[family][0]
        if family == KR and set(data) - {native, "last"}:
            raise ValueError("mixed Kraken markets")
        extra = {}
        if topic == "product":
            rows = (_product(family, data),)
        elif topic == "book":
            rows, extra = _book(family, data, query)
        elif topic == "trades":
            rows = tuple(_print(family, r) for r in _array(data["trades"] if family == CB else data[native]))
        else:
            bars = list(_candles(family, data, query, env))
            if family == CB:
                bars.sort(key=lambda r: int(r["start_us"]))
            if any(int(a["start_us"]) >= int(b["start_us"]) for a, b in zip(bars, bars[1:])):
                raise ValueError("duplicate or disordered candle interval")
            rows = tuple(bars)
        if family == KR and "last" in data:
            extra["cursor"] = _text(data["last"]) if isinstance(data["last"], str) else str(_integer(data["last"]))
        return Evidence(family, kind, source, observed, topic, rows, native, ("BTC", "USD"), **extra)
    except (KeyError, IndexError, TypeError, AttributeError) as exc:
        raise ValueError("invalid exchange evidence") from exc
