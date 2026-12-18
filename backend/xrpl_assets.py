"""XRPL asset keys and exact amounts (D8 groundwork). Pure, offline, no network.

Asset keys are venue-qualified so they can never collide with the existing Coinbase/Kraken asset
identifiers, which keep their own [A-Z0-9] checks unchanged. Nothing here changes those checks.

Grammar (canonical form):
    xrpl:XRP                          native XRP
    xrpl:<CODE>:<issuer>              issued token

- <CODE> is either the 3-character standard currency code exactly as written (case-sensitive), or a
  40-character UPPERCASE hexadecimal nonstandard code that is not the standard encoding of a
  3-character code. A 40-hex code that is the standard encoding (40 zero hex digits except the three
  code bytes) is converted to its 3-character form, so every currency has exactly one key.
- The standard code "XRP" is refused: it is disallowed on the ledger and would be confused with
  native XRP.
- <issuer> is a classic address: base58 with the XRPL alphabet, double-SHA-256 checksum, version
  byte 0x00, 25 decoded bytes.
- Native XRP is "xrpl:XRP" because XRP has no issuer, so there is no issuer part to write, and the
  bare "XRP" would look like an existing exchange asset code. The colon-separated shape makes the
  venue explicit.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, localcontext

VENUE = "xrpl"
NATIVE_XRP_KEY = "xrpl:XRP"

XRPL_B58_ALPHABET = "rpshnaf39wBUDNEGHJKLM4PQRST7VWXYZ2bcdeCg65jkm8oFqi1tuvAxyz"
_B58_INDEX = {c: i for i, c in enumerate(XRPL_B58_ALPHABET)}
ACCOUNT_VERSION = 0x00

# Standard currency codes: exactly 3 characters from this set, case-sensitive, never "XRP".
STANDARD_CODE_CHARS = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789?!@#$%^&*<>(){}[]|")
_HEX40 = re.compile(r"[0-9A-Fa-f]{40}")


class AssetKeyError(ValueError):
    """The asset key, currency code or issuer address is not valid."""


def b58_decode(text: str) -> bytes:
    if not isinstance(text, str) or not text:
        raise AssetKeyError("empty base58 text")
    number = 0
    for char in text:
        if char not in _B58_INDEX:
            raise AssetKeyError("character outside the XRPL base58 alphabet")
        number = number * 58 + _B58_INDEX[char]
    body = number.to_bytes((number.bit_length() + 7) // 8, "big") if number else b""
    leading = len(text) - len(text.lstrip(XRPL_B58_ALPHABET[0]))
    return b"\x00" * leading + body


def is_valid_classic_address(address) -> bool:
    try:
        check_classic_address(address)
    except AssetKeyError:
        return False
    return True


def check_classic_address(address) -> str:
    """Return the address if it is a valid classic XRPL account address, else raise AssetKeyError."""
    if not isinstance(address, str) or not 25 <= len(address) <= 35 or not address.startswith("r"):
        raise AssetKeyError("issuer must be a classic address starting with r")
    raw = b58_decode(address)
    if len(raw) != 25:
        raise AssetKeyError("classic address must decode to 25 bytes")
    payload, checksum = raw[:21], raw[21:]
    if hashlib.sha256(hashlib.sha256(payload).digest()).digest()[:4] != checksum:
        raise AssetKeyError("classic address checksum mismatch")
    if payload[0] != ACCOUNT_VERSION:
        raise AssetKeyError("classic address version byte is not 0x00")
    return address


def canonical_currency(code) -> str:
    """Canonical currency code: 3-character standard form, or 40-character uppercase hex."""
    if not isinstance(code, str):
        raise AssetKeyError("currency code must be text")
    if len(code) == 3:
        if any(c not in STANDARD_CODE_CHARS for c in code):
            raise AssetKeyError("standard currency code has a character that is not allowed")
        if code == "XRP":
            raise AssetKeyError("the standard currency code XRP is disallowed")
        return code
    if len(code) == 40 and _HEX40.fullmatch(code):
        raw = bytes.fromhex(code)
        if raw[0] == 0x00:
            if raw[:12] == bytes(12) and raw[15:] == bytes(5):
                try:
                    text = raw[12:15].decode("ascii")
                except UnicodeDecodeError:
                    text = None
                if text is not None and all(c in STANDARD_CODE_CHARS for c in text):
                    return canonical_currency(text)  # standard encoding: use the 3-character form
            # Nonstandard at protocol level but starts with 0x00: some APIs read it as standard. Keep hex.
        return code.upper()
    raise AssetKeyError("currency code must be 3 characters or 40 hexadecimal characters")


def ascii_currency_to_hex(text: str) -> str:
    """Encode a nonstandard ASCII currency name such as "RLUSD" (1-20 printable ASCII bytes, not a
    3-character standard code) as its 40-character uppercase hex code, zero-padded on the right."""
    if not isinstance(text, str) or not 1 <= len(text) <= 20 or not all(0x20 <= ord(c) < 0x7F for c in text):
        raise AssetKeyError("ASCII currency name must be 1-20 printable ASCII characters")
    raw = text.encode("ascii")
    if len(raw) == 3:
        return currency_to_hex(canonical_currency(text))
    if raw[0] == 0x00:
        raise AssetKeyError("nonstandard code must not start with a zero byte")
    return raw.ljust(20, b"\x00").hex().upper()


def currency_to_hex(code: str) -> str:
    """The 160-bit on-ledger form of a currency code, as 40 uppercase hex characters."""
    canonical = canonical_currency(code)
    if len(canonical) == 40:
        return canonical
    raw = bytes(12) + canonical.encode("ascii") + bytes(5)
    return raw.hex().upper()


def currency_display(code: str) -> str:
    """Display text for a currency code: ASCII when a nonstandard code is printable ASCII, else canonical.

    Display only. Never use the display text as identity: different codes can display alike.
    """
    canonical = canonical_currency(code)
    if len(canonical) == 3:
        return canonical
    raw = bytes.fromhex(canonical).rstrip(b"\x00")
    if raw and all(0x20 <= b < 0x7F for b in raw):
        return raw.decode("ascii")
    return canonical


@dataclass(frozen=True)
class AssetKey:
    currency: str | None  # None for native XRP; canonical code otherwise
    issuer: str | None  # None for native XRP

    @property
    def is_native(self) -> bool:
        return self.currency is None

    def format(self) -> str:
        if self.is_native:
            return NATIVE_XRP_KEY
        return f"{VENUE}:{self.currency}:{self.issuer}"

    def __str__(self) -> str:
        return self.format()


def make_issued_key(code, issuer) -> AssetKey:
    return AssetKey(canonical_currency(code), check_classic_address(issuer))


def parse_asset_key(key) -> AssetKey:
    """Parse a canonical XRPL asset key. Non-canonical spellings are refused, not rewritten."""
    if not isinstance(key, str):
        raise AssetKeyError("asset key must be text")
    parts = key.split(":")
    if parts[0] != VENUE:
        raise AssetKeyError("asset key must start with 'xrpl:'")
    if len(parts) == 2:
        if key != NATIVE_XRP_KEY:
            raise AssetKeyError("native XRP key is 'xrpl:XRP'")
        return AssetKey(None, None)
    if len(parts) != 3:
        raise AssetKeyError("issued token key is 'xrpl:<CODE>:<issuer>'")
    asset = make_issued_key(parts[1], parts[2])
    if asset.format() != key:
        raise AssetKeyError("asset key is not in canonical form")
    return asset


def is_xrpl_asset_key(key) -> bool:
    try:
        parse_asset_key(key)
    except AssetKeyError:
        return False
    return True


# ---------------------------------------------------------------------------------------------
# Amounts
# ---------------------------------------------------------------------------------------------

class AmountError(ValueError):
    """The amount is not valid or cannot be represented exactly."""


# xrpl.org currency formats: the comparison table says tokens have "15 decimal digits of precision",
# but the stated bounds use 16-digit mantissas: minimum nonzero absolute value
# 1000000000000000e-96 (= 1e-81) and maximum 9999999999999999e80 (about 1e96). The bounds are
# enforced here, so up to 16 significant digits are accepted when the value is inside them.
TOKEN_SIGNIFICANT_DIGITS = 16
TOKEN_MIN_NORMALIZED_EXPONENT = -96  # mantissa with 16 digits, i.e. 1e-81 for the smallest value
TOKEN_MAX_NORMALIZED_EXPONENT = 80
TOKEN_MAX_MANTISSA = 10**16 - 1

DROPS_PER_XRP = 1_000_000
MAX_XRP_DROPS = 100_000_000_000 * DROPS_PER_XRP  # 100 billion XRP = 1e17 drops

_NUMBER_TEXT = re.compile(r"-?(0|[1-9][0-9]*)(\.[0-9]+)?([eE][+-]?[0-9]+)?")


def _decimal_from_text(text) -> Decimal:
    if isinstance(text, float):
        raise AmountError("floats are not accepted; pass decimal text")
    if isinstance(text, bool):
        raise AmountError("amount must be decimal text")
    if isinstance(text, int):
        return Decimal(text)
    if isinstance(text, Decimal):
        if not text.is_finite():
            raise AmountError("amount must be finite")
        return text
    if not isinstance(text, str) or not _NUMBER_TEXT.fullmatch(text):
        raise AmountError("amount must be plain decimal text")
    try:
        return Decimal(text)
    except InvalidOperation as error:
        raise AmountError("amount must be plain decimal text") from error


def parse_token_amount(text) -> Decimal:
    """Exact issued-token amount. Rejects anything XRPL cannot represent exactly; never rounds."""
    value = _decimal_from_text(text)
    if value == 0:
        return Decimal(0)
    sign, digits, exponent = value.as_tuple()
    digits = list(digits)
    while digits and digits[0] == 0:
        digits.pop(0)
    while digits and digits[-1] == 0:  # trailing zeros carry no information
        digits.pop()
        exponent += 1
    significant = len(digits)
    if significant > TOKEN_SIGNIFICANT_DIGITS:
        raise AmountError(f"more than {TOKEN_SIGNIFICANT_DIGITS} significant digits; would need rounding")
    # Normalized form: 16-digit mantissa (significant digits left-aligned), exponent shifted.
    normalized_exponent = exponent + significant - 16
    if not TOKEN_MIN_NORMALIZED_EXPONENT <= normalized_exponent <= TOKEN_MAX_NORMALIZED_EXPONENT:
        raise AmountError("outside the XRPL token range (1e-81 to 9999999999999999e80 in absolute value)")
    return value


def format_token_amount(value) -> str:
    """Plain decimal text (no exponent) of a valid token amount."""
    amount = parse_token_amount(value)
    text = format(amount, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return "0" if text in ("-0", "") else text


def xrp_to_drops(text) -> int:
    """XRP decimal text to integer drops. Rejects fractions of a drop; never rounds."""
    value = _decimal_from_text(text)
    if value < 0:
        raise AmountError("XRP amount cannot be negative")
    with localcontext() as ctx:
        ctx.prec = 60
        drops = value * DROPS_PER_XRP
    if drops != drops.to_integral_value():
        raise AmountError("XRP amount has a fraction of a drop")
    drops = int(drops)
    if drops > MAX_XRP_DROPS:
        raise AmountError("XRP amount exceeds the maximum supply of 100 billion XRP")
    return drops


def check_drops(drops) -> int:
    if type(drops) is not int or drops < 0:
        raise AmountError("drops must be a non-negative integer")
    if drops > MAX_XRP_DROPS:
        raise AmountError("drops exceed the maximum supply")
    return drops


def drops_to_xrp(drops) -> str:
    """Integer drops to XRP decimal text, without trailing zeros."""
    check_drops(drops)
    whole, fraction = divmod(drops, DROPS_PER_XRP)
    if fraction == 0:
        return str(whole)
    return f"{whole}.{fraction:06d}".rstrip("0")
