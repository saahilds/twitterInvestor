"""Selective-follow gates for CK Trade alerts.

Rules come from the Feb–Dec 2026 closed-book backtest on the merged tweet DB
(with adverse fill slippage). Wired via ``RiskConfig.selective_follow``.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

# Inverse / levered-short ETFs — closed book was 0/5 after slip.
INVERSE_ETF_TICKERS = frozenset(
    {
        "DAMD",
        "NVD",
        "RGTZ",
        "IONZ",
        "SQQQ",
        "SOXS",
        "LABD",
        "SPXU",
        "TZA",
        "FAZ",
        "SARK",
        "WEBS",
        "UVXY",
        "VIXY",
    }
)

# Closed-book losers by ticker (not whole industries — avoids banning GOOG/META
# just because NBIS shares "Internet Content").
DENY_TICKERS = frozenset(
    {
        "NBIS",
        "BE",
        "COHR",
    }
)

# Optional industry hints for tooling/backtests; not used as a live deny gate.
TICKER_INDUSTRY: dict[str, str] = {
    "AAOI": "Communication Equipment",
    "ADTN": "Communication Equipment",
    "ALAB": "Semiconductors",
    "AMAT": "Semiconductor Equipment & Materials",
    "AMZN": "Internet Retail",
    "AXTI": "Semiconductor Equipment & Materials",
    "BE": "Electrical Equipment & Parts",
    "COHR": "Scientific & Technical Instruments",
    "CRDO": "Semiconductors",
    "CRWD": "Software—Infrastructure",
    "DAMD": "ETF",
    "FPS": "Electrical Equipment & Parts",
    "GOOG": "Internet Content & Information",
    "GOOGL": "Internet Content & Information",
    "HOOD": "Capital Markets",
    "IONQ": "Computer Hardware",
    "IONZ": "ETF",
    "KRKNF": "Scientific & Technical Instruments",
    "LITE": "Communication Equipment",
    "META": "Internet Content & Information",
    "MSFT": "Software—Infrastructure",
    "MSTR": "Software—Application",
    "MU": "Semiconductors",
    "MXL": "Semiconductors",
    "NBIS": "Internet Content & Information",
    "NFLX": "Entertainment",
    "NVD": "ETF",
    "NVDA": "Semiconductors",
    "ORCL": "Software—Infrastructure",
    "PANW": "Software—Infrastructure",
    "PENG": "Information Technology Services",
    "QCOM": "Semiconductors",
    "RGTZ": "ETF",
    "RKLB": "Aerospace & Defense",
    "SMTC": "Semiconductors",
    "SNDK": "Semiconductors",
    "SQQQ": "ETF",
    "UBER": "Software—Application",
    "VICR": "Electronic Components",
    "VST": "Utilities—Independent Power Producers",
    "ZETA": "Software—Application",
}

_UPSIZE = re.compile(r"\bupsiz(?:e|ed|ing)\b", re.IGNORECASE)
_FROM_TO = re.compile(
    r"from\s+(\d+(?:\.\d+)?)\s*%\s*to\s+(\d+(?:\.\d+)?)\s*%",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class SelectiveFollowConfig:
    enabled: bool = False
    skip_upsizes: bool = True
    skip_inverse_etfs: bool = True
    skip_deny_tickers: bool = True
    min_buy_alloc_pct: float = 2.0
    max_buy_entry_price: float = 150.0
    min_buy_entry_price: float = 20.0
    # When True, buys missing a stated "at $X" are rejected (price band can't run).
    require_buy_entry_price: bool = False
    # Short round-up: if alloc buys <1 share, round up only under these caps.
    short_round_up_enabled: bool = True
    short_round_up_min_alloc_pct: float = 1.0
    short_round_up_max_entry_price: float = 250.0
    short_round_up_max_extra_usd: float = 150.0


@dataclass(frozen=True, slots=True)
class SelectiveDecision:
    allowed: bool
    reason: str | None = None
    # When short sizing rounds up, these replace the fractional qty/notional.
    short_quantity: float | None = None
    short_notional_usd: float | None = None


def _cashtag(ticker: str) -> str:
    return re.escape(ticker.upper())


def is_upsize_text(text: str | None) -> bool:
    """Legacy whole-tweet check — prefer ``is_upsize_for_ticker``."""
    if not text:
        return False
    if _UPSIZE.search(text):
        return True
    match = _FROM_TO.search(text)
    if match is None:
        return False
    start_pct = float(match.group(1))
    end_pct = float(match.group(2))
    return end_pct > start_pct > 0


def is_upsize_for_ticker(text: str | None, ticker: str) -> bool:
    """True only when upsize / from→to weight increase is tied to this ticker."""
    if not text or not ticker:
        return False
    tag = _cashtag(ticker)

    # Require upsiz* immediately before this cashtag (not a later leg).
    if re.search(rf"\bupsiz(?:e|ed|ing)\s+\${tag}\b", text, re.IGNORECASE):
        return True
    # "$TICKER … upsized" on the same clause — stop at another cashtag.
    if re.search(
        rf"\${tag}\b(?:(?!\$[A-Za-z]).){{0,40}}\bupsiz(?:e|ed|ing)\b",
        text,
        re.IGNORECASE | re.DOTALL,
    ):
        return True

    for match in _FROM_TO.finditer(text):
        start_pct = float(match.group(1))
        end_pct = float(match.group(2))
        if not (end_pct > start_pct > 0):
            continue
        # Only the nearest cashtag before the from→to clause.
        pre = text[max(0, match.start() - 80) : match.start()]
        tags = re.findall(r"\$([A-Za-z]{1,5}(?:\.[A-Za-z])?)\b", pre)
        if tags and tags[-1].upper() == ticker.upper():
            return True
    return False


def industry_for(ticker: str) -> str | None:
    return TICKER_INDUSTRY.get(ticker.upper())


def is_inverse_etf(ticker: str) -> bool:
    return ticker.upper() in INVERSE_ETF_TICKERS


def is_deny_ticker(ticker: str) -> bool:
    return ticker.upper() in DENY_TICKERS


def evaluate_buy(
    *,
    ticker: str,
    raw_text: str | None,
    alloc_pct: float | None,
    entry_price: float | None,
    config: SelectiveFollowConfig,
) -> SelectiveDecision:
    if not config.enabled:
        return SelectiveDecision(allowed=True)

    sym = ticker.upper()
    if config.skip_inverse_etfs and is_inverse_etf(sym):
        return SelectiveDecision(allowed=False, reason="selective_inverse_etf")

    if config.skip_deny_tickers and is_deny_ticker(sym):
        return SelectiveDecision(allowed=False, reason=f"selective_deny_ticker:{sym}")

    if config.skip_upsizes and is_upsize_for_ticker(raw_text, sym):
        return SelectiveDecision(allowed=False, reason="selective_skip_upsize")

    if alloc_pct is None or float(alloc_pct) < config.min_buy_alloc_pct:
        return SelectiveDecision(allowed=False, reason="selective_alloc_too_small")

    if entry_price is None or entry_price <= 0:
        if config.require_buy_entry_price:
            return SelectiveDecision(allowed=False, reason="selective_missing_entry_price")
    else:
        if entry_price < config.min_buy_entry_price:
            return SelectiveDecision(allowed=False, reason="selective_price_too_low")
        if entry_price > config.max_buy_entry_price:
            return SelectiveDecision(allowed=False, reason="selective_price_too_high")

    return SelectiveDecision(allowed=True)


def evaluate_short_open(
    *,
    ticker: str,
    raw_text: str | None,
    alloc_pct: float | None,
    entry_price: float | None,
    portfolio_usd: float,
    config: SelectiveFollowConfig,
) -> SelectiveDecision:
    """Size or reject an equity short under selective-follow rules.

    Fractional shorts are impossible on RH. If alloc buys < 1 share, round up
    to 1 share only when confidence caps pass; otherwise skip.
    """
    if not config.enabled:
        return SelectiveDecision(allowed=True)

    sym = ticker.upper()
    if config.skip_inverse_etfs and is_inverse_etf(sym):
        return SelectiveDecision(allowed=False, reason="selective_inverse_etf")

    if config.skip_deny_tickers and is_deny_ticker(sym):
        return SelectiveDecision(allowed=False, reason=f"selective_deny_ticker:{sym}")

    if entry_price is None or entry_price <= 0:
        return SelectiveDecision(allowed=False, reason="missing_short_price")

    pct = float(alloc_pct) if alloc_pct is not None else 0.0
    if pct < config.short_round_up_min_alloc_pct:
        return SelectiveDecision(allowed=False, reason="selective_short_alloc_too_small")

    notional = float(portfolio_usd) * (pct / 100.0)
    shares = notional / float(entry_price)
    if shares >= 1.0:
        # Whole shares available within alloc — leave sizing to RiskManager.
        return SelectiveDecision(allowed=True)

    if not config.short_round_up_enabled:
        return SelectiveDecision(allowed=False, reason="selective_short_fractional")

    extra = float(entry_price) - notional
    if entry_price > config.short_round_up_max_entry_price:
        return SelectiveDecision(allowed=False, reason="selective_short_price_too_high")
    if extra > config.short_round_up_max_extra_usd:
        return SelectiveDecision(allowed=False, reason="selective_short_round_up_too_costly")

    return SelectiveDecision(
        allowed=True,
        reason="selective_short_round_up",
        short_quantity=1.0,
        short_notional_usd=round(float(entry_price), 2),
    )


def evaluate_signal(
    *,
    action: str,
    ticker: str | None,
    raw_text: str | None,
    alloc_pct: float | None,
    entry_price: float | None,
    open_short: bool = False,
    cover_short: bool = False,
    portfolio_usd: float = 10_000.0,
    config: SelectiveFollowConfig,
) -> SelectiveDecision:
    """Top-level gate used by RiskManager and offline backtests."""
    if not config.enabled:
        return SelectiveDecision(allowed=True)
    if not ticker:
        return SelectiveDecision(allowed=True)

    # Always allow exits / covers / non-buy sells through selective filters.
    if cover_short or (action == "SELL" and not open_short):
        return SelectiveDecision(allowed=True)

    if open_short:
        return evaluate_short_open(
            ticker=ticker,
            raw_text=raw_text,
            alloc_pct=alloc_pct,
            entry_price=entry_price,
            portfolio_usd=portfolio_usd,
            config=config,
        )

    if action == "BUY":
        return evaluate_buy(
            ticker=ticker,
            raw_text=raw_text,
            alloc_pct=alloc_pct,
            entry_price=entry_price,
            config=config,
        )

    return SelectiveDecision(allowed=True)
