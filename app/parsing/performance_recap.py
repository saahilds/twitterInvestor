from __future__ import annotations

import re

_MARKERS = (
    re.compile(r"\bdaily recap\b", re.IGNORECASE),
    re.compile(r"\bperformance recap\b", re.IGNORECASE),
    re.compile(r"\brecap of (?:positions|trades|the portfolio)\b", re.IGNORECASE),
    re.compile(r"\bportfolio performance\b", re.IGNORECASE),
    re.compile(r"\brecent buys\b", re.IGNORECASE),
    re.compile(r"\bhow my recent trades\b", re.IGNORECASE),
    re.compile(r"\brecent trades have played out\b", re.IGNORECASE),
)
_RETURN = re.compile(r"[+-]\d+(?:\.\d+)?\s*%")
_PAST_FILL = re.compile(r"\((?:bought|added|sold|trimmed)\s+\$", re.IGNORECASE)
_PAST_VERB = re.compile(r"\b(?:bought|added|sold|trimmed)\b", re.IGNORECASE)


def is_performance_recap(text: str | None) -> bool:
    """True when CK is scoring past trades rather than posting a new order."""
    if not text or not text.strip():
        return False
    if any(marker.search(text) for marker in _MARKERS):
        return True
    returns = len(_RETURN.findall(text))
    if returns >= 3 and _PAST_FILL.search(text):
        return True
    if returns >= 4 and _PAST_VERB.search(text):
        return True
    return False
