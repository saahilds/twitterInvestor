from __future__ import annotations

import re

from app.parsing.text_normalize import extract_action_snippet
from app.parsing.word_forms import word_family_regex

# Third-party / market commentary — not the account owner selling.
_SELL_COMMENTARY = (
    r"\bpeople sell\b",
    r"\bas people sell\b",
    r"\bsells off\b",
    r"\bsell[- ]off\b",
    r"\bsell the launch\b",
    r"\bsell the news\b",
    r"\bmarket sell\b",
    r"\bsell pressure\b",
    r"\bhaven'?t sold\b",
    r"\bhave not sold\b",
    r"\bhasn'?t sold\b",
    r"\bhas not sold\b",
    r"\bnot sold\b",
    # Corporate / thesis stats — not a live sell alert.
    r"\bthey sold\b",
    r"\bmore than they sold\b",
    r"\bsold all year\b",
    r"\bsold (?:in|during) (?:the |that )?year\b",
    r"\bbook to bill\b",
    r"\bbook[- ]to[- ]bill\b",
)

# Conditional / future tense — not an executed sell alert.
_SELL_HYPOTHETICAL = (
    r"\bwill look to sell\b",
    r"\bwill look to trim\b",
    r"\bwill possibly look to sell\b",
    r"\blook to sell\b",
    r"\blook to trim\b",
    r"\bwill sell\b",
    r"\bwill trim\b",
    r"\bmight sell\b",
    r"\bpossibly sell\b",
    r"\bplan to sell\b",
    r"\bconsider selling\b",
    r"\bif i sell\b",
)

# Imminent author sell intent (preemptive alerts).
_PREEMPTIVE_SELL = (
    r"\bgoing to sell before\b",
    r"\bgoing to sell\b",
)

# Past-tense or explicit trade-alert sell language.
_AFFIRMATIVE_SELL = (
    r"\bsold all\b",
    r"\bsold half\b",
    r"\bsold the rest\b",
    r"\bsold my\b",
    r"\bsold have\b",
    word_family_regex("sell"),
    word_family_regex("exit"),
    word_family_regex("trim"),
    word_family_regex("cut"),
    r"\bclosed out\b",
    r"\bclose out\b",
    r"\bclose the\b",
    r"\bclose position\b",
    # Avoid bare "close" ("close to bottomed out" is not a sell).
    r"\bclos(?:ed|es|ing)\b",
    r"\btaking profit\b",
    r"\btake profit\b",
    # Loss-taking slang: "Taking the L on $ALAB".
    r"\btak(?:e|ing|es|en)\s+the\s+l\b",
    r"\btook\s+the\s+l\b",
    word_family_regex("reduce"),
    r"\bended up trimming\b",
    r"\bfreeing up some cash\b",
    r"\bfreeing up cash\b",
    word_family_regex("downsize"),
)

# Recounting a past round-trip — not a live sell alert.
_PAST_TRADE_RECAP = (
    r"\beventually sold\b",
    r"\bcovered\b",
    r"\band sold at\b",
    r"\bhad sold\b",
    r"\bpreviously sold\b",
    r"\bsold at \$[\d.]+\.\s",
    r"\bsell yesterday\b",
    r"\bmy sell (?:at|around|near)\b",
    r"\bdespite my sell\b",
    r"\bcash from (?:the )?\$?[A-Za-z]{1,5}\s+sell\b",
    r"\bfrom the \$?[A-Za-z]{1,5}\s+sell\b",
)


def _matches_any(patterns: tuple[str, ...], text: str) -> bool:
    return any(re.search(pattern, text) for pattern in patterns)


def is_past_sell_context_only(ticker: str, text: str) -> bool:
    """True when every $TICKER mention only cites a prior sale / funding source.

    Used to stop shared BUY from trading a name that appears only as
    \"cash from the $NVDA sell yesterday\" while other tickers are upsized.
    """
    symbol = (ticker or "").strip().upper()
    if not symbol or not text:
        return False
    mentions = list(re.finditer(rf"\${re.escape(symbol)}\b", text, flags=re.IGNORECASE))
    if not mentions:
        return False
    lower = text.lower()
    sym = re.escape(symbol.lower())
    # Require sell/sold near the cashtag so live "Sold $NVDA" still trades.
    # Build with concatenation — rf"\\${sym}" doubles the backslash.
    near_patterns = (
        r"cash from (?:the )?\$" + sym + r"(?:\s|\n){0,48}sell",
        r"from the \$" + sym + r"(?:\s|\n){0,48}sell",
        r"\$" + sym + r"(?:\s|\n){0,24}sell yesterday",
        r"despite my (?:\$" + sym + r"\s+)?sell",
        r"my \$" + sym + r"(?:\s|\n){0,24}sell",
    )
    for match in mentions:
        start = max(0, match.start() - 56)
        end = min(len(lower), match.end() + 56)
        window = lower[start:end]
        if not any(re.search(pattern, window) for pattern in near_patterns):
            return False
    return True


def sell_suppressed_by_watch(text: str) -> bool:
    """Past trade recap + current watch interest — not a live sell alert."""
    from app.parsing.watch_conviction import infer_watch_conviction

    if infer_watch_conviction(text) is None:
        return False
    lower = text.lower()
    return _matches_any(_PAST_TRADE_RECAP, lower)


def is_affirmative_sell_intent(text: str) -> bool:
    """True when the tweet is an executed or explicit sell alert, not commentary."""
    snippet = extract_action_snippet(text).lower()

    if sell_suppressed_by_watch(text):
        return False
    if _matches_any(_SELL_COMMENTARY, snippet):
        return False

    # Remove future/conditional phrases so "will look to trim" does not
    # false-trigger on the bare "trim" token, while still allowing
    # "Trimming $ADEA … will look to trim elsewhere" to count as a sell.
    # Also strip past-sell recaps ("cash from the $NVDA sell yesterday").
    cleaned = snippet
    for pattern in _SELL_HYPOTHETICAL:
        cleaned = re.sub(pattern, " ", cleaned)
    for pattern in _PAST_TRADE_RECAP:
        cleaned = re.sub(pattern, " ", cleaned)

    if _matches_any(_AFFIRMATIVE_SELL, cleaned):
        return True
    if _matches_any(_PREEMPTIVE_SELL, cleaned):
        return True
    if _matches_any(_SELL_HYPOTHETICAL, snippet):
        return False
    return False
