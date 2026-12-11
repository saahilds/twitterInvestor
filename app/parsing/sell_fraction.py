from __future__ import annotations

import re

from app.parsing.text_normalize import extract_action_snippet
from app.parsing.word_forms import keyword_match_pattern

_FROM_TO_WEIGHT = re.compile(
    r"from\s+(\d+(?:\.\d+)?)\s*(?:%|percent|pct)\s+to\s+(\d+(?:\.\d+)?)\s*(?:%|percent|pct)",
    re.IGNORECASE,
)
_DOWN_TO_WEIGHT = re.compile(
    r"(?:down\s+to|(?:trim(?:med|ming|s)?|reduc(?:e|es|ed|ing))\s+(?:down\s+)?to)"
    r"\s+(\d+(?:\.\d+)?)\s*(?:%|percent|pct)",
    re.IGNORECASE,
)
_PERCENT = re.compile(r"(\d+(?:\.\d+)?)\s*(?:%|percent|pct)\b", re.IGNORECASE)
_NUMERIC_FRACTION = re.compile(r"\b(\d+)\s*/\s*(\d+)\b")
_WORD_FRACTIONS: tuple[tuple[str, float], ...] = (
    ("three quarters", 0.75),
    ("two thirds", 2 / 3),
    ("one third", 1 / 3),
    ("a third", 1 / 3),
    ("three quarter", 0.75),
    ("two third", 2 / 3),
    ("one quarter", 0.25),
    ("a quarter", 0.25),
    ("half position", 0.5),
    ("half my", 0.5),
    ("half of", 0.5),
    ("half the", 0.5),
    ("sold half", 0.5),
    ("sell half", 0.5),
    ("half", 0.5),
    ("50%", 0.5),
)
# Base forms — conjugations matched via keyword_match_pattern.
_PHRASE_DEFAULTS: tuple[tuple[str, float], ...] = (
    ("trim", 0.25),
    ("reduce", 0.5),
    ("taking profit", 0.5),
    ("take profit", 0.5),
    ("closed out", 1.0),
    ("close out", 1.0),
    ("close", 1.0),
    ("sold all", 1.0),
    ("sell all", 1.0),
    ("out of", 1.0),
    ("sell", 1.0),
    ("exit", 1.0),
)


def has_portfolio_weight_reduction(text: str) -> bool:
    """True when the tweet states a lower portfolio weight (from A% to B%, A > B)."""
    snippet = extract_action_snippet(text)
    match = _FROM_TO_WEIGHT.search(snippet) or _FROM_TO_WEIGHT.search(text)
    if match is None:
        return False
    return float(match.group(1)) > float(match.group(2)) > 0


def infer_target_portfolio_pct(text: str) -> float | None:
    """Extract a target portfolio weight % from 'down to / trimmed to X%' phrasing.

    Does not match ``from A% to B%`` (that remains a relative sell fraction).
    """
    snippet = extract_action_snippet(text)
    # Prefer from-to as relative sizing — not a target weight.
    if _FROM_TO_WEIGHT.search(snippet) or _FROM_TO_WEIGHT.search(text):
        return None
    match = _DOWN_TO_WEIGHT.search(snippet) or _DOWN_TO_WEIGHT.search(text)
    if match is None:
        return None
    pct = float(match.group(1))
    if 0 < pct <= 100:
        return pct
    return None


def has_explicit_sell_sizing(text: str) -> bool:
    """Return whether the tweet gives an exact sell fraction/target/full exit."""
    snippet = extract_action_snippet(text).lower()
    full = text.lower()
    if infer_target_portfolio_pct(text) is not None:
        return True
    if _FROM_TO_WEIGHT.search(snippet) or _FROM_TO_WEIGHT.search(full):
        return True
    if _PERCENT.search(snippet):
        return True
    if any(phrase in snippet for phrase, _ in _WORD_FRACTIONS):
        return True
    if _numeric_fraction(snippet) is not None:
        return True
    full_exit_phrases = (
        "closed out",
        "close out",
        "close",
        "sold all",
        "sell all",
        "out of",
        "sell",
        "exit",
    )
    return any(keyword_match_pattern(phrase).search(snippet) for phrase in full_exit_phrases)


def infer_sell_fraction(text: str, *, default_fraction: float = 1.0) -> float:
    """Map sell tweet wording to a fraction of the open position (0–1)."""
    snippet = extract_action_snippet(text).lower()
    full = text.lower()

    from_to = _FROM_TO_WEIGHT.search(snippet) or _FROM_TO_WEIGHT.search(full)
    if from_to is not None:
        start_pct = float(from_to.group(1))
        end_pct = float(from_to.group(2))
        if start_pct > end_pct > 0:
            return min(1.0, max(0.0, (start_pct - end_pct) / start_pct))

    numeric = _numeric_fraction(snippet) or _numeric_fraction(full)
    if numeric is not None:
        return numeric

    # "Exited $RGTZ for a 2% loss" is a full exit. The percent is P&L, not size.
    if keyword_match_pattern("exit").search(snippet) or keyword_match_pattern("exit").search(full):
        for phrase, fraction in _WORD_FRACTIONS:
            if phrase in snippet and phrase != "50%":
                return fraction
        return 1.0

    # Target-weight trims are sized in risk; fall through to phrase defaults (e.g. trim→0.25).
    if infer_target_portfolio_pct(text) is not None:
        for phrase, fraction in sorted(_PHRASE_DEFAULTS, key=lambda item: len(item[0]), reverse=True):
            if keyword_match_pattern(phrase).search(snippet) or keyword_match_pattern(phrase).search(
                full
            ):
                return fraction
        return min(1.0, max(0.0, default_fraction))

    for match in _PERCENT.finditer(snippet):
        after = snippet[match.end() : match.end() + 16]
        if re.match(r"\s*(?:loss|gain|winner|loser|profit|down|up)\b", after):
            continue
        pct = float(match.group(1))
        if pct > 0:
            return min(1.0, pct / 100.0)

    for phrase, fraction in _WORD_FRACTIONS:
        if phrase in snippet:
            return fraction

    for phrase, fraction in sorted(_PHRASE_DEFAULTS, key=lambda item: len(item[0]), reverse=True):
        if keyword_match_pattern(phrase).search(snippet):
            return fraction

    return min(1.0, max(0.0, default_fraction))


def _numeric_fraction(text: str) -> float | None:
    """``1/3``, ``1/2``, ``2/3``, ``3/4`` — a share of the position, not a price."""
    match = _NUMERIC_FRACTION.search(text)
    if match is None:
        return None
    numerator = int(match.group(1))
    denominator = int(match.group(2))
    if denominator <= 0 or numerator <= 0:
        return None
    return min(1.0, numerator / denominator)
