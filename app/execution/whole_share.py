"""Whole-share fallback when Robinhood rejects a fractional open."""

from __future__ import annotations

import math

# Phrases Robinhood has returned for names that are not fractionally tradable.
_FRACTIONAL_REJECTION_SNIPPETS = (
    "fractional position",
    "fractional positions",
    "new fractional",
    "fractional trad",
    "not eligible for fractional",
    "cannot be traded fractionally",
    "fractional shares are not",
    "fractional trading is unavailable",
    "does not support fractional",
)

WHOLE_SHARE_QTY_ZERO = "whole_share_qty_zero"


def is_fractional_rejection(message: str | None) -> bool:
    text = (message or "").lower()
    return any(snippet in text for snippet in _FRACTIONAL_REJECTION_SNIPPETS)


def whole_share_quantity(amount_usd: float, price: float) -> int:
    """floor(dollars / price). Never rounds up, so the notional stays within cash."""
    if amount_usd <= 0 or price <= 0:
        return 0
    return int(math.floor(float(amount_usd) / float(price)))


def whole_shares_to_sell(quantity: float, *, held: float | None = None) -> int:
    """floor(shares), and never more than the shares currently held."""
    if quantity <= 0:
        return 0
    capped = quantity if held is None else min(quantity, max(0.0, held))
    return int(math.floor(capped))


def broker_error_text(response: object) -> str | None:
    """Pull a human error out of a Robinhood order payload that has no order id."""
    if not isinstance(response, dict):
        return None
    if response.get("id") or response.get("order_id"):
        return None
    for key in ("detail", "error", "message"):
        value = response.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    non_field = response.get("non_field_errors")
    if isinstance(non_field, list):
        for item in non_field:
            if isinstance(item, str) and item.strip():
                return item.strip()
    elif isinstance(non_field, str) and non_field.strip():
        return non_field.strip()
    return None


def open_fractional_allowed(instrument: object) -> bool | None:
    """Whether a new fractional position can be opened.

    ``None`` means the instrument payload did not say. ``position_closing_only``
    still allows a fractional sell of an existing lot, so callers pass
    ``opening=True`` only for buys.
    """
    if not isinstance(instrument, dict):
        return None
    flag = str(instrument.get("fractional_tradability") or "").strip().lower()
    if not flag:
        return None
    if flag == "tradable":
        return True
    if flag in {"untradable", "position_closing_only"}:
        return False
    return None
