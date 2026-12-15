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


def _ticker_cashtag(ticker: str) -> str:
    return re.escape(ticker.upper())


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


def is_short_open_for_ticker(text: str, ticker: str) -> bool:
    """True when this ticker is the one being shorted in ``text``.

    Requires the short verb to sit near ``$TICKER``, so a prior "Shorted $PANW"
    line does not turn a later commentary cashtag into a short.
    """
    if not text or not ticker:
        return False
    if _LEVERED_SHORT.search(text):
        # Levered inverse-ETF phrasing is never a short sale of this ticker.
        pass
    tag = _ticker_cashtag(ticker)
    # "Shorted $CRWD with 1% port" / "shorting the $PANW"
    tied = re.compile(
        rf"\b(?:shorted|shorting|short)\s+(?:the\s+)?\${tag}\b",
        re.IGNORECASE,
    )
    if tied.search(text):
        if re.search(rf"\b\d+x\s+short\s+(?:the\s+)?\${tag}\b", text, re.IGNORECASE):
            return False
        return True
    # Shared verb covering several cashtags: "Shorted $PANW and $CRWD".
    # Only cashtags and light separators may sit between the verb and this ticker,
    # so a later "Also watching $NET" line does not inherit the short.
    shared = re.compile(
        rf"\b(?:shorted|shorting)\s+(?:the\s+)?"
        rf"(?:\$[A-Za-z]{{1,5}}(?:\.[A-Za-z])?\s*(?:(?:,|and|or|/|&)\s*)*)*"
        rf"\${tag}\b",
        re.IGNORECASE,
    )
    return shared.search(text) is not None


def is_short_cover(text: str) -> bool:
    """True when the text is buying to close a short."""
    if not text:
        return False
    return _COVER.search(text) is not None


def is_short_cover_for_ticker(text: str, ticker: str) -> bool:
    """True when this ticker is the short being covered."""
    if not text or not ticker:
        return False
    if not is_short_cover(text):
        return False
    tag = _ticker_cashtag(ticker)
    # "Covered the $CRWD short" / "covering my CRWD short"
    named = re.compile(
        rf"\bcover(?:ed|ing)?\b[\s\S]{{0,40}}\${tag}\b[\s\S]{{0,20}}\bshort\b"
        rf"|\bcover(?:ed|ing)?\b[\s\S]{{0,40}}\b{tag}\b[\s\S]{{0,20}}\bshort\b"
        rf"|\bcover(?:ed|ing)?\b[\s\S]{{0,20}}\bshort\b[\s\S]{{0,40}}\${tag}\b",
        re.IGNORECASE,
    )
    if named.search(text):
        return True
    # "Covered the short" with only this cashtag in the segment.
    cashtags = re.findall(r"\$([A-Za-z]{1,5}(?:\.[A-Za-z])?)\b", text)
    if not cashtags:
        return True
    return any(name.upper() == ticker.upper() for name in cashtags)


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


def extract_limit_price_for_ticker(text: str, ticker: str) -> float | None:
    """Prefer the 'at $X' that sits on the same short clause as this ticker."""
    if not text or not ticker:
        return None
    tag = _ticker_cashtag(ticker)
    near = re.compile(
        rf"\${tag}\b[\s\S]{{0,80}}?\bat\s*\$\s*(\d+(?:\.\d+)?)"
        rf"|\bat\s*\$\s*(\d+(?:\.\d+)?)[\s\S]{{0,80}}?\${tag}\b",
        re.IGNORECASE,
    )
    match = near.search(text)
    if match is not None:
        raw = match.group(1) or match.group(2)
        price = float(raw)
        if price > 0:
            return price
    return extract_limit_price(text)
