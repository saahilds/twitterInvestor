from __future__ import annotations

import re
from dataclasses import dataclass, field

_PORTFOLIO_UPDATE = re.compile(r"\bportfolio\s+update\b", re.IGNORECASE)
_ROW = re.compile(
    r"^\s*\$?([A-Za-z]{1,5}(?:\.[A-Za-z]{1,2})?)"
    r"(?:\s*\(\s*(S|SHORT)\s*\))?"
    r"\s+(\d{1,2}(?:\.\d+)?)\s*%?\s*$",
    re.IGNORECASE,
)
_TICKER_ONLY = re.compile(
    r"^\s*\$?([A-Za-z]{1,5}(?:\.[A-Za-z]{1,2})?)(?:\s*\(\s*(S|SHORT)\s*\))?\s*$",
    re.IGNORECASE,
)
_WEIGHT_ONLY = re.compile(r"^\s*(\d{1,2}(?:\.\d+)?)\s*%\s*$")
_SHORT_MARK = re.compile(r"^\s*\(\s*(S|SHORT)\s*\)\s*$", re.IGNORECASE)


@dataclass(slots=True)
class PortfolioHolding:
    ticker: str
    weight_pct: float
    short: bool = False


@dataclass(slots=True)
class ParsedPortfolioImage:
    holdings: list[PortfolioHolding] = field(default_factory=list)
    weight_sum: float = 0.0
    complete: bool = False
    warnings: list[str] = field(default_factory=list)


def is_portfolio_update(text: str) -> bool:
    """True when CK's post is a portfolio update, which often carries the book as an image."""
    return bool(_PORTFOLIO_UPDATE.search(text or ""))


def parse_portfolio_text(text: str) -> ParsedPortfolioImage:
    """Parse holdings from OCR text or a manually typed portfolio table."""
    lines = [line.strip() for line in (text or "").splitlines() if line.strip()]
    holdings = _rows_from_paired_lines(lines)
    if len(holdings) < 3:
        zipped = _rows_from_split_columns(lines)
        if len(zipped) > len(holdings):
            holdings = zipped

    warnings: list[str] = []
    deduped: list[PortfolioHolding] = []
    seen: set[str] = set()
    for row in holdings:
        if row.ticker in seen:
            warnings.append(f"duplicate:{row.ticker}")
            deduped = [item for item in deduped if item.ticker != row.ticker]
        seen.add(row.ticker)
        deduped.append(row)

    weight_sum = round(sum(row.weight_pct for row in deduped), 2)
    complete = len(deduped) >= 5 and 95.0 <= weight_sum <= 105.0
    if deduped and not complete:
        warnings.append(f"weight_sum:{weight_sum}")
    return ParsedPortfolioImage(
        holdings=deduped,
        weight_sum=weight_sum,
        complete=complete,
        warnings=warnings,
    )


def _rows_from_paired_lines(lines: list[str]) -> list[PortfolioHolding]:
    holdings: list[PortfolioHolding] = []
    for line in lines:
        match = _ROW.match(line)
        if not match:
            continue
        weight = float(match.group(3))
        if weight <= 0 or weight > 100:
            continue
        holdings.append(
            PortfolioHolding(
                ticker=match.group(1).upper(),
                weight_pct=weight,
                short=bool(match.group(2)),
            )
        )
    return holdings


def _rows_from_split_columns(lines: list[str]) -> list[PortfolioHolding]:
    """Recover a table when OCR reads the ticker column and the weight column separately."""
    tickers: list[tuple[str, bool]] = []
    weights: list[float] = []
    pending_short = False
    for line in lines:
        if _SHORT_MARK.match(line):
            pending_short = True
            if tickers:
                ticker, _short = tickers[-1]
                tickers[-1] = (ticker, True)
            continue
        ticker_match = _TICKER_ONLY.match(line)
        if ticker_match:
            tickers.append((ticker_match.group(1).upper(), bool(ticker_match.group(2)) or pending_short))
            pending_short = False
            continue
        weight_match = _WEIGHT_ONLY.match(line)
        if weight_match:
            weight = float(weight_match.group(1))
            if 0 < weight <= 100:
                weights.append(weight)
    if len(tickers) < 3 or len(tickers) != len(weights):
        return []
    return [
        PortfolioHolding(ticker=ticker, weight_pct=weight, short=short)
        for (ticker, short), weight in zip(tickers, weights, strict=True)
    ]
