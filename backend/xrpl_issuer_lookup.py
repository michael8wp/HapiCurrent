"""XRPL issuer name lookup by two-way domain verification (D8 groundwork). Display only, never identity.

Steps:
1. account_info for the issuer on a public XRPL JSON-RPC server (ledger_index "validated").
2. Read the account's Domain field and hex-decode it as ASCII/punycode.
3. Fetch https://<domain>/.well-known/xrp-ledger.toml over HTTPS.
4. Verified only if the toml lists the issuer address back, in [[ACCOUNTS]] address or
   [[CURRENCIES]] issuer, or in the custom [[ISSUERS]] address / [[TOKENS]] issuer sections that
   ripple.com uses. Either direction alone is not authoritative.

The name is display text: a name on the [[TOKENS]], [[ISSUERS]], [[ACCOUNTS]] or [[CURRENCIES]] entry that lists the
issuer, else the [ORGANIZATION] name, else the first [[PRINCIPALS]] name, else the domain. The toml
has no dedicated issuer-name field. Third-party label services (XRPL Meta, XRPScan, Bithomp) are not used and are not
proof; they could be optional unverified display sources later.

Cache: in-memory with a TTL (default 24 h). The lookup is display-only, so losing it on restart costs
one refetch, and it avoids a journal schema migration for data that is not ledger evidence.

Network is injectable: pass rpc_call(url, payload) -> dict and https_get(url) -> (status, body bytes).
"""

from __future__ import annotations

import json
import re
import time
import tomllib
import urllib.request
from dataclasses import dataclass, replace
from typing import Callable

from backend.xrpl_assets import check_classic_address, AssetKeyError

XRPL_MAINNET_JSON_RPC = "https://xrplcluster.com/"
XRPL_MAINNET_JSON_RPC_RIPPLE = "https://s1.ripple.com:51234/"
XRPL_TESTNET_JSON_RPC = "https://s.altnet.rippletest.net:51234/"

DEFAULT_TTL_SECONDS = 24 * 60 * 60
MAX_TOML_BYTES = 256 * 1024
MAX_REDIRECTS = 3

_DOMAIN = re.compile(r"(?=.{1,253}$)([a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}")


@dataclass(frozen=True)
class IssuerLookup:
    issuer: str
    name: str | None
    domain: str | None
    verified: bool
    checked_at: float  # Unix seconds
    error: str | None = None
    server: str | None = None

    def to_dict(self) -> dict:
        return {"issuer": self.issuer, "name": self.name, "domain": self.domain, "verified": self.verified,
                "checked_at": self.checked_at, "error": self.error, "server": self.server}


def decode_domain(domain_hex) -> str | None:
    """Hex Domain field to a lowercase hostname, or None if missing or not a plain hostname (or https URL of one)."""
    if not isinstance(domain_hex, str) or not domain_hex:
        return None
    try:
        text = bytes.fromhex(domain_hex).decode("ascii").strip().lower()
    except (ValueError, UnicodeDecodeError):
        return None
    # Some issuers store a URL (the RLUSD issuer stores "https://ripple.com/"). Accept an https URL
    # whose path is empty or "/", and use its host. Anything else (http, paths, ports) is refused.
    if "://" in text or "/" in text:
        match = re.fullmatch(r"https://([^/:?#]+)/?", text)
        if not match:
            return None
        text = match.group(1)
    return text if _DOMAIN.fullmatch(text) else None


def _https_only_redirect_handler():
    class Handler(urllib.request.HTTPRedirectHandler):
        count = 0

        def redirect_request(self, req, fp, code, msg, headers, newurl):
            if not newurl.lower().startswith("https://"):
                raise OSError("redirect to a non-HTTPS URL refused")
            Handler.count += 1
            if Handler.count > MAX_REDIRECTS:
                raise OSError("too many redirects")
            return super().redirect_request(req, fp, code, msg, headers, newurl)
    return Handler()


def default_rpc_call(url: str, payload: dict) -> dict:
    request = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"),
                                     headers={"Content-Type": "application/json"}, method="POST")
    with urllib.request.urlopen(request, timeout=15) as response:
        return json.loads(response.read(MAX_TOML_BYTES).decode("utf-8"))


def default_https_get(url: str) -> tuple[int, bytes]:
    if not url.startswith("https://"):
        raise OSError("only HTTPS is allowed")
    opener = urllib.request.build_opener(_https_only_redirect_handler())
    request = urllib.request.Request(url, headers={"User-Agent": "hapicurrent-issuer-lookup"})
    with opener.open(request, timeout=15) as response:
        return response.status, response.read(MAX_TOML_BYTES + 1)


def _toml_lists_issuer(data: dict, issuer: str) -> bool:
    for entry in data.get("ACCOUNTS") or []:
        if isinstance(entry, dict) and entry.get("address") == issuer:
            return True
    for entry in data.get("CURRENCIES") or []:
        if isinstance(entry, dict) and entry.get("issuer") == issuer:
            return True
    # Observed on ripple.com (2026-12-15): custom [[ISSUERS]] (address) and [[TOKENS]] (issuer) sections,
    # which list the RLUSD issuer. Custom sections are allowed by the toml specification.
    for entry in data.get("ISSUERS") or []:
        if isinstance(entry, dict) and entry.get("address") == issuer:
            return True
    for entry in data.get("TOKENS") or []:
        if isinstance(entry, dict) and entry.get("issuer") == issuer:
            return True
    return False


def _toml_name(data: dict, issuer: str) -> str | None:
    # Prefer a name on the entry that lists this issuer, then [ORGANIZATION] name, then a principal.
    for section, field in (("TOKENS", "issuer"), ("ISSUERS", "address"), ("ACCOUNTS", "address"),
                           ("CURRENCIES", "issuer")):
        for entry in data.get(section) or []:
            if isinstance(entry, dict) and entry.get(field) == issuer and isinstance(entry.get("name"), str)                     and entry["name"].strip():
                return entry["name"].strip()
    organization = data.get("ORGANIZATION")
    if isinstance(organization, dict) and isinstance(organization.get("name"), str) and organization["name"].strip():
        return organization["name"].strip()
    for entry in data.get("PRINCIPALS") or []:
        if isinstance(entry, dict) and isinstance(entry.get("name"), str) and entry["name"].strip():
            return entry["name"].strip()
    return None


class IssuerLookupService:
    def __init__(self, server_url: str = XRPL_MAINNET_JSON_RPC, *, rpc_call: Callable = default_rpc_call,
                 https_get: Callable = default_https_get, clock: Callable[[], float] = time.time,
                 ttl_seconds: float = DEFAULT_TTL_SECONDS):
        if not isinstance(server_url, str) or not server_url.startswith("https://"):
            raise ValueError("server_url must be an https:// JSON-RPC URL")
        self.server_url = server_url
        self.rpc_call = rpc_call
        self.https_get = https_get
        self.clock = clock
        self.ttl_seconds = ttl_seconds
        self._cache: dict[str, IssuerLookup] = {}

    def lookup(self, issuer: str, *, refresh: bool = False) -> IssuerLookup:
        check_classic_address(issuer)
        now = self.clock()
        cached = self._cache.get(issuer)
        if cached is not None and not refresh and 0 <= now - cached.checked_at < self.ttl_seconds:
            return cached
        result = replace(self._lookup_uncached(issuer, now), server=self.server_url)
        self._cache[issuer] = result
        return result

    def _lookup_uncached(self, issuer: str, now: float) -> IssuerLookup:
        def fail(reason, domain=None, name=None):
            return IssuerLookup(issuer, name, domain, False, now, reason)

        try:
            reply = self.rpc_call(self.server_url, {"method": "account_info", "params": [
                {"account": issuer, "ledger_index": "validated"}]})
        except Exception as error:
            return fail(f"account_info request failed: {type(error).__name__}")
        result = reply.get("result") if isinstance(reply, dict) else None
        if not isinstance(result, dict):
            return fail("account_info response has no result")
        if result.get("status") == "error" or "error" in result:
            return fail(f"account_info error: {result.get('error')}")
        account_data = result.get("account_data")
        if not isinstance(account_data, dict):
            return fail("account_info response has no account_data")
        if not account_data.get("Domain"):
            return fail("issuer account has no Domain field")
        domain = decode_domain(account_data.get("Domain"))
        if domain is None:
            return fail("Domain field is not a plain hostname")

        try:
            status, body = self.https_get(f"https://{domain}/.well-known/xrp-ledger.toml")
        except Exception as error:
            return fail(f"toml fetch failed: {type(error).__name__}", domain)
        if status != 200:
            return fail(f"toml fetch returned HTTP {status}", domain)
        if len(body) > MAX_TOML_BYTES:
            return fail("toml file too large", domain)
        try:
            data = tomllib.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, tomllib.TOMLDecodeError):
            return fail("toml file is not valid TOML", domain)
        name = _toml_name(data, issuer) or domain
        if not _toml_lists_issuer(data, issuer):
            return fail("toml does not list the issuer address back", domain, name)
        return IssuerLookup(issuer, name, domain, True, now, None)
