from __future__ import annotations

import json
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.db_models import PortfolioSyncReport, utc_now
from app.parsing.portfolio_image import ParsedPortfolioImage

MIN_SYNC_USD = 25.0


@dataclass(frozen=True, slots=True)
class SleeveLot:
    ticker: str
    shares: float
    price: float | None


@dataclass(frozen=True, slots=True)
class SyncTrade:
    ticker: str
    action: str
    detail: str
    amount_usd: float | None = None


def propose_sync_trades(
    parsed: ParsedPortfolioImage,
    lots: list[SleeveLot],
    *,
    sleeve_usd: float,
    min_usd: float = MIN_SYNC_USD,
) -> list[SyncTrade]:
    """Compare a parsed CK book with this sleeve. Does not place orders."""
    if not parsed.complete or sleeve_usd <= 0:
        return []

    by_ticker = {lot.ticker.upper(): lot for lot in lots}
    targets = {row.ticker.upper(): row for row in parsed.holdings}
    trades: list[SyncTrade] = []

    for row in parsed.holdings:
        ticker = row.ticker.upper()
        if row.short:
            trades.append(
                SyncTrade(
                    ticker=ticker,
                    action="SHORT",
                    detail=f"CK short {ticker} {row.weight_pct:g}% — sleeve does not open shorts from this check",
                )
            )
            continue
        lot = by_ticker.get(ticker)
        price = lot.price if lot is not None else None
        if lot is not None and lot.shares > 0 and (price is None or price <= 0):
            trades.append(
                SyncTrade(
                    ticker=ticker,
                    action="REVIEW",
                    detail=f"REVIEW {ticker} — sleeve holds shares but no price was available",
                )
            )
            continue
        current = 0.0
        if lot is not None and price is not None and price > 0:
            current = lot.shares * price
        target = sleeve_usd * (row.weight_pct / 100.0)
        delta = target - current
        if abs(delta) < min_usd:
            continue
        action = "BUY" if delta > 0 else "SELL"
        trades.append(
            SyncTrade(
                ticker=ticker,
                action=action,
                amount_usd=round(abs(delta), 2),
                detail=f"{action} {ticker} about ${abs(delta):.0f} toward {row.weight_pct:g}%",
            )
        )

    for ticker, lot in by_ticker.items():
        if ticker in targets or lot.shares <= 0:
            continue
        price = lot.price
        value = lot.shares * price if price is not None and price > 0 else None
        if value is not None and value < min_usd:
            continue
        amount = None if value is None else round(value, 2)
        trades.append(
            SyncTrade(
                ticker=ticker,
                action="SELL",
                amount_usd=amount,
                detail=f"SELL {ticker} — not in CK's portfolio update",
            )
        )
    return trades


def save_sync_report(
    db: Session,
    *,
    tweet_id: str,
    complete: bool,
    trades: list[SyncTrade],
    detail: str,
) -> PortfolioSyncReport:
    existing = db.execute(
        select(PortfolioSyncReport).where(PortfolioSyncReport.tweet_id == tweet_id)
    ).scalar_one_or_none()
    payload = json.dumps(
        [
            {
                "ticker": trade.ticker,
                "action": trade.action,
                "detail": trade.detail,
                "amount_usd": trade.amount_usd,
            }
            for trade in trades
        ]
    )
    if existing is None:
        existing = PortfolioSyncReport(
            tweet_id=tweet_id,
            complete=complete,
            trades_json=payload,
            detail=detail,
            created_at=utc_now(),
        )
        db.add(existing)
    else:
        existing.complete = complete
        existing.trades_json = payload
        existing.detail = detail
    db.commit()
    db.refresh(existing)
    return existing


def _allowed_media_url(url: str) -> bool:
    from urllib.parse import urlparse

    parsed = urlparse(url)
    return parsed.scheme == "https" and parsed.hostname == "pbs.twimg.com"


def _download_image(url: str) -> str:
    import tempfile
    import urllib.request

    if not _allowed_media_url(url):
        raise ValueError("media_url_not_allowed")
    request = urllib.request.Request(url, headers={"User-Agent": "twitterInvestor/1.0"})
    with urllib.request.urlopen(request, timeout=20) as response:
        payload = response.read()
    handle = tempfile.NamedTemporaryFile(suffix=".jpg", delete=False)
    handle.write(payload)
    handle.close()
    return handle.name


def parse_portfolio_update(text: str, media_urls: list[str]) -> ParsedPortfolioImage:
    from app.parsing.image_ocr import ocr_image_text
    from app.parsing.portfolio_image import parse_portfolio_text

    parsed = parse_portfolio_text(text)
    if parsed.complete:
        return parsed
    for url in media_urls:
        path = None
        try:
            path = _download_image(url)
            parsed = parse_portfolio_text(ocr_image_text(path))
            if parsed.complete:
                return parsed
        except Exception:
            continue
        finally:
            if path:
                try:
                    import os

                    os.unlink(path)
                except OSError:
                    pass
    return parsed


async def review_portfolio_update(
    *,
    tweet,
    manager,
    session_factory,
    logger,
    sleeve_usd: float,
) -> None:
    """Parse a portfolio update and record needed trades. Never places orders."""
    import asyncio

    from app.execution.robinhood_broker import RobinhoodBroker
    from app.portfolio.sleeve_shares import sleeve_ledger

    parsed = await asyncio.to_thread(
        parse_portfolio_update,
        tweet.text,
        list(getattr(tweet, "media_urls", None) or []),
    )
    if not parsed.complete:
        logger.info(
            "portfolio_update_unparsed",
            extra={"event_type": "portfolio_sync", "tweet_id": tweet.tweet_id},
        )
        return

    include_simulation = not (
        isinstance(manager.broker, RobinhoodBroker) and manager.settings.live_trading_enabled
    )
    prices: dict[str, float] = {}
    getter = getattr(manager.broker, "get_holdings", None)
    if callable(getter) and isinstance(manager.broker, RobinhoodBroker):
        holdings, error = await asyncio.to_thread(getter)
        if not error:
            for row in holdings:
                if row.last_price:
                    prices[row.ticker.upper()] = row.last_price

    with session_factory() as db:
        ledger = sleeve_ledger(
            db,
            manager_id=manager.id,
            include_simulation=include_simulation,
        )
        lots: list[SleeveLot] = []
        for ticker, position in ledger.positions.items():
            if position.shares_held <= 0:
                continue
            price = prices.get(ticker)
            if price is None and isinstance(manager.broker, RobinhoodBroker):
                quote = getattr(manager.broker, "get_quote", None)
                if callable(quote):
                    bid, ask = await asyncio.to_thread(quote, ticker)
                    price = bid or ask
            lots.append(SleeveLot(ticker=ticker, shares=position.shares_held, price=price))

        # Names CK holds that this sleeve does not still need a price to size the buy.
        for row in parsed.holdings:
            ticker = row.ticker.upper()
            if row.short or ticker in prices:
                continue
            if isinstance(manager.broker, RobinhoodBroker):
                quote = getattr(manager.broker, "get_quote", None)
                if callable(quote):
                    bid, ask = await asyncio.to_thread(quote, ticker)
                    if ask or bid:
                        prices[ticker] = ask or bid or 0.0
            if ticker not in {lot.ticker for lot in lots}:
                lots.append(SleeveLot(ticker=ticker, shares=0.0, price=prices.get(ticker)))

        trades = propose_sync_trades(parsed, lots, sleeve_usd=sleeve_usd)
        if not trades:
            logger.info(
                "portfolio_update_already_aligned",
                extra={"event_type": "portfolio_sync", "tweet_id": tweet.tweet_id},
            )
            return
        detail = "; ".join(trade.detail for trade in trades)[:500]
        save_sync_report(
            db,
            tweet_id=tweet.tweet_id,
            complete=True,
            trades=trades,
            detail=detail,
        )
        logger.info(
            "portfolio_sync_trades_needed",
            extra={
                "event_type": "portfolio_sync",
                "tweet_id": tweet.tweet_id,
                "trade_count": len(trades),
            },
        )
