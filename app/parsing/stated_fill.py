from __future__ import annotations

import re

_CASHTAG = re.compile(r"\$([A-Za-z]{1,5}(?:\.[A-Za-z])?)\b")
_PRICE = r"(\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)"
_FILL_CUE = rf"(?:(?:filled\s+)?(?:at|@)|here\s+at)\s*\$\s*{_PRICE}"
_RECAP_PRICE = re.compile(
    r"(?:"
    r"bought\s+\d+\s+days?\s+ago"
    r"|bought(?:\s+(?:these|those|the|my|our))?(?:\s+shares)?"
    r"|(?:my\s+|our\s+)?entry(?:\s+price)?"
    r"|cost(?:\s+basis)?"
    r")"
    r"[\s\S]{0,40}?"
    rf"(?:at\s*)?\$\s*{_PRICE}",
    re.IGNORECASE,
)
_PAST_SELL = re.compile(r"\b(?:trimmed|sold|cut|cutting)\b", re.IGNORECASE)
_PAST_BUY = re.compile(r"\b(?:bought|added|upsized|grabbed)\b", re.IGNORECASE)
_STALE_TIME = re.compile(r"\b(?:last week|yesterday|on monday|days? ago)\b", re.IGNORECASE)


def _ticker_tag(ticker: str) -> str:
    return re.escape(ticker.strip().upper())


def _positive_price(raw: str | None) -> float | None:
    if raw is None:
        return None
    price = float(raw.replace(",", ""))
    return price if price > 0 else None


def _cashtag_matches(text: str) -> list[re.Match[str]]:
    return list(_CASHTAG.finditer(text or ""))


def _cashtags(text: str) -> list[str]:
    return [match.group(1).upper() for match in _cashtag_matches(text)]


def _local_windows(text: str, ticker: str) -> list[str]:
    """Windows from each mention of this ticker to the next different cashtag."""
    if not text or not ticker:
        return []
    wanted = ticker.strip().upper()
    matches = _cashtag_matches(text)
    windows: list[str] = []
    for index, match in enumerate(matches):
        if match.group(1).upper() != wanted:
            continue
        prefix_start = 0
        for earlier in reversed(matches[:index]):
            if earlier.group(1).upper() != wanted:
                prefix_start = earlier.end()
                break
        end = len(text)
        for later in matches[index + 1 :]:
            if later.group(1).upper() != wanted:
                end = later.start()
                break
        windows.append(text[prefix_start:end])
    if windows:
        return windows
    if re.search(rf"\b{re.escape(wanted)}\b", text, re.IGNORECASE):
        return [text]
    return []


def _cue_index(window: str, match: re.Match[str]) -> int:
    cue = re.search(r"(?:at|@)\s*\$", match.group(0), re.IGNORECASE)
    return match.start() + (cue.start() if cue is not None else 0)


def _reject_candidate(window: str, match: re.Match[str], action: str | None) -> bool:
    cue_at = _cue_index(window, match)
    prefix = window[max(0, cue_at - 36) : cue_at]
    sentence_end = re.search(r"[.!?\n]", window[match.end() :])
    suffix_limit = match.end() + (sentence_end.start() if sentence_end is not None else 28)
    suffix = window[match.end() : min(len(window), suffix_limit)]
    nearby = f"{prefix} {match.group(0)} {suffix}"
    if "stop" in prefix.lower():
        return True
    if _STALE_TIME.search(nearby):
        return True
    action_key = (action or "").upper()
    if action_key == "BUY" and _PAST_SELL.search(prefix):
        return True
    if action_key == "SELL" and _PAST_BUY.search(prefix):
        return True
    return False


def _price_in_window(
    window: str,
    ticker: str,
    action: str | None,
    *,
    allow_price_before_ticker: bool,
) -> float | None:
    tag = _ticker_tag(ticker)
    ticker_match = re.search(rf"\${tag}\b", window, re.IGNORECASE)
    if ticker_match is None:
        return None

    after = re.compile(_FILL_CUE, re.IGNORECASE)
    for match in after.finditer(window, ticker_match.end()):
        if _reject_candidate(window, match, action):
            continue
        price = _positive_price(match.group(1))
        if price is not None:
            return price

    if not allow_price_before_ticker:
        return None
    before = re.compile(
        rf"{_FILL_CUE}(?:(?!\$[A-Za-z])[\s\S]){{0,80}}?\${tag}\b",
        re.IGNORECASE,
    )
    for match in before.finditer(window):
        between = window[match.end() : ticker_match.start()]
        if re.search(r"[.!?]", between):
            continue
        if _reject_candidate(window, match, action):
            continue
        price = _positive_price(match.group(1))
        if price is not None:
            return price
    return None


def extract_stated_fill_price(
    text: str | None,
    ticker: str | None,
    action: str | None = None,
) -> float | None:
    """CK's posted fill for this ticker, or None when the tweet omits it."""
    if not text or not ticker:
        return None
    tags = _cashtags(text)
    first_tag = tags[0] if tags else None
    allow_before = first_tag == ticker.strip().upper()
    for window in _local_windows(text, ticker):
        price = _price_in_window(
            window,
            ticker,
            action,
            allow_price_before_ticker=allow_before,
        )
        if price is not None:
            return price
    return None


def extract_recap_entry_price(text: str | None, ticker: str | None) -> float | None:
    """Entry CK recaps on a close tweet, such as 'bought 2 days ago at $52.42'."""
    if not text or not ticker:
        return None
    windows = _local_windows(text, ticker)
    tags = set(_cashtags(text))
    if tags == {ticker.strip().upper()} and text not in windows:
        windows = [*windows, text]

    sell_price = extract_stated_fill_price(text, ticker, action="SELL")
    for window in windows:
        for match in _RECAP_PRICE.finditer(window):
            price = _positive_price(match.group(1))
            if price is None:
                continue
            if sell_price is not None and abs(price - sell_price) < 1e-9:
                continue
            return price
    return None
