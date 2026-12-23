from __future__ import annotations

import re

_SHOW_MORE = re.compile(r"\bshow more\b", re.IGNORECASE)
# Timeline cards sometimes drop the Show more control and stop near X's old limit.
_SILENT_CUT_MIN = 260
_SENTENCE_END = re.compile(r"[.!?…\"')\]]$")


def tweet_text_is_truncated(text: str | None) -> bool:
    """True when the stored post still ends in X's collapsed Show more control."""
    return bool(text and _SHOW_MORE.search(text))


def order_block_reason(text: str | None, *, text_truncated: bool = False) -> str | None:
    """Why this post must not place an order, or None when trading may proceed."""
    from app.parsing.performance_recap import is_performance_recap
    from app.parsing.portfolio_image import is_portfolio_update

    if text_truncated or tweet_text_is_truncated(text):
        return "tweet_truncated"
    if is_performance_recap(text):
        return "performance_recap"
    if is_portfolio_update(text):
        return "portfolio_update"
    return None


def tweet_needs_full_text(text: str | None) -> bool:
    """True when the timeline text should be replaced from Show more or the status page."""
    if not text or not text.strip():
        return False
    if tweet_text_is_truncated(text):
        return True
    stripped = text.strip()
    if len(stripped) < _SILENT_CUT_MIN:
        return False
    # A finished post usually ends a sentence. A silent cut often stops mid-line.
    return not bool(_SENTENCE_END.search(stripped))
