"""Equity-only guards shared by the parser path, risk checks, and the supervisor."""

from __future__ import annotations

import re

# OCC-style compact symbols, e.g. AAPL250117C00150000.
_OCC = re.compile(r"^[A-Z]{1,6}\d{6}[CP]\d{8}$")
_EQUITY = re.compile(r"^[A-Z]{1,5}$")

# Keys the supervisor must not send. Presence rejects the decision.
OPTION_BODY_FIELDS = frozenset(
    {
        "strike",
        "expiry",
        "expiration",
        "expiration_date",
        "call",
        "put",
        "calls",
        "puts",
        "contracts",
        "contract",
        "option_type",
        "option",
        "right",
        "occ_symbol",
        "multiplier",
    }
)


def is_option_like_ticker(ticker: str | None) -> bool:
    """True for OCC symbols, digit-bearing roots, or call/put wording in the symbol."""
    if not ticker:
        return False
    raw = ticker.strip().upper()
    compact = re.sub(r"[\s\-/]", "", raw)
    if _OCC.match(compact):
        return True
    if any(ch.isdigit() for ch in compact):
        return True
    if re.search(r"\b(CALL|PUT|CALLS|PUTS)\b", raw):
        return True
    return False


def is_plain_equity_ticker(ticker: str | None) -> bool:
    """US equity / ETF root: 1–5 letters, no class suffix and no digits."""
    if not ticker:
        return False
    return _EQUITY.fullmatch(ticker.strip().upper()) is not None


def contains_option_fields(value: object) -> bool:
    """Walk a JSON-like body for option keys at any depth."""
    if isinstance(value, dict):
        for key, nested in value.items():
            if str(key).strip().lower() in OPTION_BODY_FIELDS:
                return True
            if contains_option_fields(nested):
                return True
        return False
    if isinstance(value, list):
        return any(contains_option_fields(item) for item in value)
    return False
