from __future__ import annotations

import re

# "Shorted $PANW" / "shorting $CRWD" / "short $NET".
# "2x short $IONZ" is a buy of an inverse ETF, not a short sale.
_SHORT_VERB = re.compile(r"\b(?:shorted|shorting)\b", re.IGNORECASE)
_SHORT_TICKER = re.compile(r"\bshort\s+(?:the\s+)?\$[A-Za-z]", re.IGNORECASE)
# Allow newlines inside "(2x short\n$AMD)" parentheticals from the scraper.
_LEVERED_SHORT = re.compile(
    r"\b\d+x\s+short\s+(?:the\s+)?\$[A-Za-z]",
    re.IGNORECASE | re.DOTALL,
)
_LEVERED_SHORT_TICKER = (
    r"\b\d+x\s+short\s+(?:the\s+)?\${tag}\b"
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


def is_levered_short_of_ticker(text: str, ticker: str) -> bool:
    """True for inverse-ETF language naming this underlying (``2x short $AMD``)."""
    if not text or not ticker:
        return False
    tag = _ticker_cashtag(ticker)
    return (
        re.search(
            _LEVERED_SHORT_TICKER.format(tag=tag),
            text,
            re.IGNORECASE | re.DOTALL,
        )
        is not None
    )


def is_short_open_for_ticker(text: str, ticker: str) -> bool:
    """True when this ticker is the one being shorted in ``text``.

    Requires the short verb to sit near ``$TICKER``, so a prior "Shorted $PANW"
    line does not turn a later commentary cashtag into a short.
    """
    if not text or not ticker:
        return False
    # Parenthetical / hedge language: "(2x short $AMD)" is a buy of an inverse
    # ETF, never a short sale of AMD. Newlines between "short" and "$AMD" are
    # common in the scraped timeline.
    if is_levered_short_of_ticker(text, ticker):
        return False
    tag = _ticker_cashtag(ticker)
    # "Shorted $CRWD with 1% port" / "shorting the $PANW"
    tied = re.compile(
        rf"\b(?:shorted|shorting|short)\s+(?:the\s+)?\${tag}\b",
        re.IGNORECASE | re.DOTALL,
    )
    if tied.search(text):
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


def extract_limit_price_for_ticker(
    text: str,
    ticker: str,
    *,
    allow_untied_fallback: bool = True,
) -> float | None:
    """Prefer the 'at $X' that sits on the same clause as this ticker.

    When ``allow_untied_fallback`` is False, do not grab an unrelated price
    elsewhere in the tweet (needed for multi-leg buys).
    """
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
    if not allow_untied_fallback:
        return None
    return extract_limit_price(text)
