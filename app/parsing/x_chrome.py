"""Drop X profile-page chrome that the scraper saves when tweet text is missing."""

from __future__ import annotations

import re

# "31s", "2m", "3h", "1d", "Dec 9", "Dec 9, 2026".
_RELATIVE_TIME = re.compile(r"^\d+\s*[smhd]$", re.IGNORECASE)
_MONTH_DAY = re.compile(
    r"^(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\s+\d{1,2}(?:,\s*\d{4})?$",
    re.IGNORECASE,
)
_NUMERIC_DATE = re.compile(r"^\d{1,2}[/-]\d{1,2}(?:[/-]\d{2,4})?$")
_HANDLE = re.compile(r"^@[A-Za-z0-9_]{1,15}$")
_CHROME_WORDS = frozenset(
    {
        "subscribers",
        "subscriber",
        "follow",
        "following",
        "promoted",
    }
)


def _is_chrome_tail(line: str) -> bool:
    item = line.strip()
    if not item or item in {"·", "•", "∙"}:
        return True
    lowered = item.lower().rstrip(".")
    if lowered in _CHROME_WORDS:
        return True
    return bool(_RELATIVE_TIME.match(item) or _MONTH_DAY.match(item) or _NUMERIC_DATE.match(item))


def strip_embedded_quote(text: str) -> str:
    """Drop a quoted tweet the scraper appends after the author's own text.

    A quoted post shows up as a later ``@handle`` line. Reposts stay intact.
    """
    if not text:
        return text
    lines = text.splitlines()
    for index, line in enumerate(lines):
        if index < 2 or not _HANDLE.match(line.strip()):
            continue
        before = "\n".join(lines[:index])
        if "reposted" in before.lower():
            continue
        body = before.strip()
        if body:
            return body
    return text


def strip_x_page_chrome(text: str, *, account: str | None = None) -> str:
    """Remove a leading ``Name / @handle / time / Subscribers`` block.

    Only the poster's own chrome is removed, and only when ``@handle`` is on
    its own line near the start. Reposts are left alone so another account's
    text is not treated as this account's trade alert. A different ``@handle``
    than ``account`` (when given) is also left alone.
    """
    if not text:
        return text
    lines = text.splitlines()
    nonempty = [index for index, line in enumerate(lines) if line.strip()]
    if len(nonempty) < 2:
        return text

    handle_at: int | None = None
    handle = ""
    for index in nonempty[:8]:
        candidate = lines[index].strip()
        if _HANDLE.match(candidate):
            handle_at = index
            handle = candidate[1:]
            break
    if handle_at is None:
        return text
    if account and handle.lower() != account.lstrip("@").lower():
        return text

    prefix = "\n".join(lines[: handle_at + 5]).lower()
    if "reposted" in prefix:
        return text

    cursor = handle_at + 1
    skipped = 0
    while cursor < len(lines) and skipped < 6:
        if _is_chrome_tail(lines[cursor]):
            cursor += 1
            skipped += 1
            continue
        break
    body = "\n".join(lines[cursor:]).strip()
    return body or text
