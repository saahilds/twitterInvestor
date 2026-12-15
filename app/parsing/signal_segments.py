from __future__ import annotations

import re
from dataclasses import dataclass

from app.parsing.option_guard import is_plain_equity_ticker

# Cashtags including class shares like $BRK.B
_CASHTAG = re.compile(r"\$([A-Za-z]{1,5}(?:\.[A-Za-z])?)\b")
# "$$13.94" is a price, not two cashtags. Collapse before scanning.
_DOUBLE_DOLLAR_PRICE = re.compile(r"\${2,}(?=\d)")

# Start of a new trade action — used to split multi-ticker tweets.
# Match at line starts *or* after sentence punctuation so
# "Sold $QCOM…. Opened $GOOGL…" splits mid-paragraph.
_ACTION_BOUNDARY = re.compile(
    r"(?i)(?:^|(?<=\n)|(?<=[.!?]\s)|(?<=[.!?]\n))\s*(?:"
    r"also\s+)?"
    r"(?:"
    r"adding|added|add\b|buying|bought|buy\b|"
    r"trimming|trimmed|trim\b|"
    r"cutting|cut\b|"
    r"selling|sold|sell\b|"
    r"shorted|shorting|"
    r"exited|exiting|exit\b|"
    r"closing|closed|close\b|"
    r"entered|entering|opened|opening|"
    r"\d+(?:\.\d+)?%\s*position(?:\s+in)?|"
    r"taking profit|took (?:a |the )?position|starter|"
    r"tak(?:e|ing|es)\s+the\s+l|took\s+the\s+l|"
    r"scaling|scale in|reducing|reduced|reduce\b|"
    r"swapped|swapping|swap\b|upsizing|upsized|upsize\b"
    r")"
)


@dataclass(frozen=True, slots=True)
class SignalSegment:
    """One ticker-scoped slice of a tweet ready to classify."""

    ticker: str
    local_text: str
    start: int
    end: int


def segment_trade_units(text: str) -> list[SignalSegment]:
    """Split a tweet into per-ticker action snippets.

    Multi-cashtag posts (e.g. adding INTC + META, trimming ADEA) become one
    segment per cashtag. Single-cashtag tweets return one segment over the
    full actionable text.
    """
    stripped = _DOUBLE_DOLLAR_PRICE.sub("$", text.strip())
    if not stripped:
        return []

    matches = list(_CASHTAG.finditer(stripped))
    if not matches:
        return []

    if len(matches) == 1:
        match = matches[0]
        return [
            SignalSegment(
                ticker=match.group(1).upper(),
                local_text=stripped,
                start=0,
                end=len(stripped),
            )
        ]

    # Prefer action-phrase boundaries; fall back to midpoints between cashtags.
    boundaries = _action_split_points(stripped)
    segments: list[SignalSegment] = []
    for index, match in enumerate(matches):
        ticker = match.group(1).upper()
        start = _segment_start(stripped, match.start(), index, matches, boundaries)
        end = _segment_end(stripped, match.end(), index, matches, boundaries)
        local = stripped[start:end].strip()
        if not local:
            # Minimal fallback: a window around the cashtag.
            local = stripped[max(0, match.start() - 80) : min(len(stripped), match.end() + 80)].strip()
        segments.append(SignalSegment(ticker=ticker, local_text=local, start=start, end=end))

    return _dedupe_segments(segments)


def _action_split_points(text: str) -> list[int]:
    return [match.start() for match in _ACTION_BOUNDARY.finditer(text)]


def _segment_start(
    text: str,
    cashtag_start: int,
    index: int,
    matches: list[re.Match[str]],
    boundaries: list[int],
) -> int:
    prior_end = matches[index - 1].end() if index > 0 else 0
    # Nearest action boundary at or before this cashtag, after the prior cashtag.
    candidates = [b for b in boundaries if prior_end <= b <= cashtag_start]
    if candidates:
        return candidates[-1]
    if index == 0:
        return 0
    # Midpoint between prior cashtag and this one — snap to whitespace so
    # "Swapped" is not split into "Swappe" / "d for".
    return _snap_split_to_whitespace(text, (prior_end + cashtag_start) // 2, prior_end, cashtag_start)


def _segment_end(
    text: str,
    cashtag_end: int,
    index: int,
    matches: list[re.Match[str]],
    boundaries: list[int],
) -> int:
    if index + 1 >= len(matches):
        return len(text)
    next_start = matches[index + 1].start()
    # Nearest action boundary for the next segment.
    candidates = [b for b in boundaries if cashtag_end <= b <= next_start]
    if candidates:
        return candidates[0]
    return _snap_split_to_whitespace(text, (cashtag_end + next_start) // 2, cashtag_end, next_start)


def _snap_split_to_whitespace(text: str, mid: int, lo: int, hi: int) -> int:
    """Prefer a whitespace boundary near ``mid`` within ``[lo, hi]``."""
    if lo >= hi:
        return mid
    mid = min(max(mid, lo), hi)
    if mid < len(text) and text[mid].isspace():
        return mid
    left = right = mid
    while left > lo or right < hi:
        if left > lo:
            left -= 1
            if text[left].isspace():
                return left + 1
        if right < hi:
            if text[right].isspace():
                return right
            right += 1
    return mid


# All-caps tokens that are English, not tickers, in a Trade-header post.
_BARE_TICKER_STOPLIST = frozenset(
    {
        "TRADE",
        "BUY",
        "SELL",
        "BUYING",
        "SELLING",
        "BOUGHT",
        "SOLD",
        "EXIT",
        "EXITED",
        "I",
        "THE",
        "ETF",
        "CEO",
        "A",
        "AN",
        "AND",
        "OR",
        "TO",
        "IN",
        "ON",
        "AT",
        "FOR",
        "OF",
        "MY",
        "IT",
        "IS",
        "BE",
        "WE",
        "US",
        "ALL",
        "NEW",
        "NOT",
        "HEY",
        "GUYS",
        "IF",
        "SO",
        "BUT",
        "WITH",
        "FROM",
        "THIS",
        "THAT",
        "HERE",
        "JUST",
        "OUT",
        "UP",
        "DAY",
        "CPI",
        "EMA",
        "SMA",
        "RSI",
        "MACD",
        "VWAP",
        "RR",
        "CFO",
        "CEO",
        "COO",
        "CTO",
        "DCA",
        "IPO",
        "AX",
        "NSA",
        "DOWN",
        "CNN",
        "CNBC",
        "WSJ",
        "FED",
        "GDP",
        "CPI",
        "PPI",
        "EPS",
        "ATH",
        "SEC",
        "FDA",
        "DOJ",
        "USA",
        "USD",
        "IMO",
        "FYI",
        "YTD",
        "NFA",
        "HODL",
        "FOMC",
        "NFP",
        "SWING",
        "OPTIONS",
        "ALERT",
        "UPDATE",
        "SHORT",
        "TERM",
        "GRABBED",
        "HOLDING",
        "GAINS",
    }
)


def bare_equity_tickers(text: str) -> list[str]:
    """Uppercase 2–5 letter tokens that can be equity tickers, in appearance order.

    One-letter tokens are skipped. ``Taking the L`` would otherwise become a
    ticker, and real one-letter names are still read when written as ``$F``.
    """
    found: list[str] = []
    for match in re.finditer(r"\b([A-Z]{2,5})\b", text):
        token = match.group(1)
        if token in _BARE_TICKER_STOPLIST or not is_plain_equity_ticker(token):
            continue
        if token not in found:
            found.append(token)
    return found


def _dedupe_segments(segments: list[SignalSegment]) -> list[SignalSegment]:
    """Keep first occurrence of each ticker (CK often repeats thesis cashtags)."""
    seen: set[str] = set()
    unique: list[SignalSegment] = []
    for segment in segments:
        if segment.ticker in seen:
            continue
        # Skip thesis-only repeats that share almost no action language.
        seen.add(segment.ticker)
        unique.append(segment)
    return unique
