"""Stop-loss setup vs stopped-out fill language."""

from __future__ import annotations

import re

from app.parsing.text_normalize import extract_action_snippet

# Place / announce a resting stop (executable once Phase 2 is live/paper).
_STOP_LOSS_SETUP = (
    r"\bstop[- ]?loss(?:es)?\b",
    r"\bset(?:ting)? (?:a |my |the )?stop\b",
    r"\bstops? set (?:at|@)\b",
    r"\bstop (?:set |placed )?(?:at|@)\b",
    r"\bplaced (?:a |my |the )?stop\b",
    r"\braised (?:my |the )?stop\b",
    r"\bmoved (?:my |the )?stop\b",
    r"\bupdated (?:my |the )?stop\b",
)

# Author reports the stop already filled — confirm, do not place a new sell.
_STOPPED_OUT = (
    r"\bstopped out\b",
    r"\bstop(?:ped)? (?:got )?hit\b",
    r"\bhit (?:my |the )?stop\b",
    r"\bstop (?:was )?triggered\b",
)

_STOP_PRICE = re.compile(
    r"(?i)(?:stop(?:[- ]?loss)?(?:\s+(?:set|placed|raised|moved|updated))?\s+(?:at|@)\s*|stop\s+(?:at|@)\s*)\$?\s*(\d+(?:\.\d+)?)"
)
_STOP_FRACTION = re.compile(
    r"(?i)\b(?:stopped out of|stop(?:ping)? out(?: of)?)\s+(?:half|1\/2|50%|\d+(?:\.\d+)?%)\b"
    r"|\b(\d+(?:\.\d+)?)%\s+(?:stop|position)\b"
    r"|\bstop(?:ping)?\s+(\d+(?:\.\d+)?)%\b"
)


def is_stop_loss_setup(text: str) -> bool:
    """True when the author is setting / moving a stop loss (not selling now)."""
    snippet = extract_action_snippet(text).lower()
    if is_stopped_out(snippet):
        return False
    return any(re.search(pattern, snippet) for pattern in _STOP_LOSS_SETUP)


def is_stopped_out(text: str) -> bool:
    """True when the author reports a stop already filled."""
    snippet = extract_action_snippet(text).lower()
    return any(re.search(pattern, snippet) for pattern in _STOPPED_OUT)


def is_stop_move(text: str) -> bool:
    """True when language implies cancel+replace of an existing stop."""
    snippet = extract_action_snippet(text).lower()
    return bool(
        re.search(r"\b(?:raised|moved|updated|tightened|trailing)\b.*\bstop\b", snippet)
        or re.search(r"\bstop\b.*\b(?:raised|moved|updated|tightened)\b", snippet)
    )


def extract_stop_price(text: str) -> float | None:
    snippet = extract_action_snippet(text)
    match = _STOP_PRICE.search(snippet)
    if not match:
        # Fallback: first $price near the word stop.
        near = re.search(
            r"(?i)stop[^$]{0,40}\$\s*(\d+(?:\.\d+)?)",
            snippet,
        )
        if not near:
            return None
        return float(near.group(1))
    return float(match.group(1))


def extract_stop_sell_fraction(text: str) -> float | None:
    """Optional fraction of the position covered by the stop; None → full position."""
    snippet = extract_action_snippet(text).lower()
    if re.search(r"\bhalf\b|\b1\/2\b|\b50%\b", snippet) and (
        "stop" in snippet or "stopped" in snippet
    ):
        return 0.5
    match = _STOP_FRACTION.search(snippet)
    if not match:
        return None
    for group in match.groups():
        if group is None:
            continue
        value = float(group)
        if value > 1.0:
            value = value / 100.0
        return max(0.0, min(1.0, value))
    return None
