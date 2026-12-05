from __future__ import annotations

import re

from app.parsing.text_normalize import extract_action_snippet

# Portfolio allocation cues — avoid bare "%" (e.g. "30% off highs").
_PORTFOLIO_ALLOC = re.compile(
    r"(\d+(?:\.\d+)?)\s*(?:%|percent|pct)\s*(?:port(?:folio)?|position|weight)\b",
    re.IGNORECASE,
)
_STARTING_ALLOC = re.compile(
    r"starting\s+a\s+(\d+(?:\.\d+)?)\s*%\s*(?:\$)?",
    re.IGNORECASE,
)
_ADDITION_PORT = re.compile(
    r"(?:addition|added|adding|add)\s+(?:an?\s+)?(\d+(?:\.\d+)?)\s*%\s*port",
    re.IGNORECASE,
)
_ENTERED_WEIGHT = re.compile(
    r"(?:entered|entering|at)\s+a\s+(\d+(?:\.\d+)?)\s*%\s*weight",
    re.IGNORECASE,
)
# "Swapped that for 3% in $SMTC" / "put 2% into $COHR"
_PCT_IN_TICKER = re.compile(
    r"(?:for|into|in)\s+(\d+(?:\.\d+)?)\s*%\s*(?:port(?:folio)?\s+)?(?:in(?:to)?\s+)?\$",
    re.IGNORECASE,
)
_PCT_INTO = re.compile(
    r"(\d+(?:\.\d+)?)\s*%\s*(?:port(?:folio)?\s+)?in(?:to)?\s+\$",
    re.IGNORECASE,
)
# "with a 3% position at $67" / "with 2% at $71.60"
_WITH_PCT = re.compile(
    r"\bwith\s+(?:an?\s+)?(\d+(?:\.\d+)?)\s*(?:%|percent|pct)"
    r"(?:\s+(?:port(?:folio)?|position|weight))?(?:\s+at\b)?",
    re.IGNORECASE,
)
# "Added $HOOD 1% at $85.85" (ticker/newlines may sit between the verb and the %)
# Require `$` before the price so "down 30% at 52-week lows" is not an allocation.
_ADDED_PCT_AT_PRICE = re.compile(
    r"(?:added|adding|add|bought|buying|buy)\b[\s\S]{0,120}?"
    r"\b(\d+(?:\.\d+)?)\s*(?:%|percent|pct)\s*at\s*\$\s*\d",
    re.IGNORECASE,
)
# Segment already classified as a buy: "1% at $85.85"
_PCT_AT_PRICE = re.compile(
    r"\b(\d+(?:\.\d+)?)\s*(?:%|percent|pct)\s*at\s*\$\s*\d",
    re.IGNORECASE,
)
# "Upsized $NFLX from 3% to 4% at $63" — destination weight is not the add size.
_FROM_TO_WEIGHT = re.compile(
    r"from\s+(\d+(?:\.\d+)?)\s*(?:%|percent|pct)\s+to\s+(\d+(?:\.\d+)?)\s*(?:%|percent|pct)",
    re.IGNORECASE,
)

_ALLOC_PATTERNS = (
    _ADDITION_PORT,
    _STARTING_ALLOC,
    _ENTERED_WEIGHT,
    _PORTFOLIO_ALLOC,
    _PCT_IN_TICKER,
    _PCT_INTO,
    _WITH_PCT,
    _ADDED_PCT_AT_PRICE,
    _PCT_AT_PRICE,
)


def infer_portfolio_allocation_pct(text: str) -> float | None:
    """Extract an explicit portfolio allocation % from a buy tweet, if present."""
    snippet = extract_action_snippet(text)
    from_to = _FROM_TO_WEIGHT.search(snippet) or _FROM_TO_WEIGHT.search(text)
    if from_to is not None:
        start_pct = float(from_to.group(1))
        end_pct = float(from_to.group(2))
        # Upsize: trade the delta, not the destination weight (avoids 4% buys on 3→4).
        if end_pct > start_pct > 0:
            delta = end_pct - start_pct
            if 0 < delta <= 100:
                return delta
        return None
    for pattern in _ALLOC_PATTERNS:
        match = pattern.search(snippet)
        if match is None:
            match = pattern.search(text)
        if match is not None:
            pct = float(match.group(1))
            if 0 < pct <= 100:
                return pct
    return None
