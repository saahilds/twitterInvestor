from __future__ import annotations

import re

# "Shorted $PANW" / "shorting $CRWD" / "short $NET".
# "2x short $IONZ" is a buy of an inverse ETF, not a short sale.
_SHORT_VERB = re.compile(r"\b(?:shorted|shorting)\b", re.IGNORECASE)
_SHORT_TICKER = re.compile(r"\bshort\s+(?:the\s+)?\$[A-Za-z]", re.IGNORECASE)
_LEVERED_SHORT = re.compile(
    r"\b\d+x\s+short\s+(?:the\s+)?\$[A-Za-z]",
    re.IGNORECASE,
)
# "covered the short" / "covering my $CRWD short". Not a past recap by itself.
_COVER = re.compile(
    r"\bcover(?:ed|ing)?\b(?:\s+\$?[A-Za-z][A-Za-z0-9.]*){0,8}\s+short\b|\bshort\s+cover\b",
    re.IGNORECASE,
)
_AT_PRICE = re.compile(r"\bat\s*\$\s*(\d+(?:\.\d+)?)", re.IGNORECASE)


def is_short_open(text: str) -> bool:
    """True when the text is opening a short sale.

    Inverse-ETF language ("2x short $RGTZ") and commentary ("in the short run")
    are not short sales.
    """
    if not text:
        return False
    if _SHORT_VERB.search(text):
        return True
    if _LEVERED_SHORT.search(text):
        return False
    return _SHORT_TICKER.search(text) is not None


def is_short_cover(text: str) -> bool:
    """True when the text is buying to close a short."""
    if not text:
        return False
    return _COVER.search(text) is not None


def extract_limit_price(text: str) -> float | None:
    """Return the stated 'at $X' price, if the text has one."""
    if not text:
        return None
    match = _AT_PRICE.search(text)
    if match is None:
        return None
    price = float(match.group(1))
    if price <= 0:
        return None
    return price
