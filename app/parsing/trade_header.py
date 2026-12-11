"""Detect CK-style Trade alert headers that force BUY/SELL classification."""

from __future__ import annotations

import enum
import re

from app.parsing.x_chrome import strip_x_page_chrome

# Alert emoji / separators that wrap headers such as 🚨Trade🚨.
_MARK = r"[\U0001F6A8\U0001F514⚠⚠️🚨]"
# Optional words around "trade": "Swing trade", "Swing Trade Exit", "Day Trade",
# "Short-term Trade", "Trade Update", "Trade Alert". The match is only at the
# start of the header line so "in and out trade" later in the body does not count.
_HEADER = re.compile(
    rf"""
    ^\s*
    (?:{_MARK}+\s*)*
    (?P<pre>(?:[A-Za-z][A-Za-z-]*\s+){{0,3}})?
    trade\b
    (?P<post>(?:\s+[A-Za-z][A-Za-z-]*){{0,3}})?
    \s*
    (?:{_MARK}+\s*)*
    """,
    re.IGNORECASE | re.VERBOSE,
)


class TradeHeaderKind(str, enum.Enum):
    NONE = "none"
    TRADE = "trade"
    SWING = "swing"
    EXIT = "exit"
    SWING_EXIT = "swing_exit"
    OPTIONS = "options"


def _header_line(text: str) -> str:
    stripped = strip_x_page_chrome(text).lstrip("\ufeff\u200b\u200c\u200d")
    if not stripped:
        return ""
    if _HEADER.match(stripped):
        return stripped.splitlines()[0]
    for line in stripped.splitlines():
        candidate = line.strip()
        if candidate:
            return candidate
    return ""


def classify_trade_header(text: str) -> TradeHeaderKind:
    """Classify the alert header after X page chrome is removed."""
    line = _header_line(text)
    match = _HEADER.match(line)
    if match is None:
        return TradeHeaderKind.NONE
    # Prefix words ("Swing", "Day", "Options") only count inside an alert
    # marker. Otherwise "watching trade volume" looks like a header.
    if match.group("pre") and not re.search(_MARK, line):
        return TradeHeaderKind.NONE
    words = f"{match.group('pre') or ''} {match.group('post') or ''}".lower()
    if "option" in words:
        return TradeHeaderKind.OPTIONS
    is_exit = "exit" in words
    is_swing = "swing" in words
    if is_exit and is_swing:
        return TradeHeaderKind.SWING_EXIT
    if is_exit:
        return TradeHeaderKind.EXIT
    if is_swing:
        return TradeHeaderKind.SWING
    return TradeHeaderKind.TRADE


def has_trade_header(text: str) -> bool:
    """True when the tweet opens with a Trade alert that this bot may act on.

    Options alerts are not trade headers. X page chrome before the alert is ignored.
    """
    kind = classify_trade_header(text)
    return kind not in {TradeHeaderKind.NONE, TradeHeaderKind.OPTIONS}


def is_swing_exit_header(text: str) -> bool:
    return classify_trade_header(text) == TradeHeaderKind.SWING_EXIT


def is_swing_entry_header(text: str) -> bool:
    return classify_trade_header(text) == TradeHeaderKind.SWING
