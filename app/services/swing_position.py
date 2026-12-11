"""Shares this bot bought for a swing, separate from the rest of the account."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.db_models import SignalAction, Trade, Tweet
from app.parsing.trade_header import is_swing_entry_header, is_swing_exit_header

_EXECUTED = frozenset({"filled", "simulated", "submitted", "open"})


def _shares(trade: Trade) -> float:
    if trade.quantity is not None and trade.quantity > 0:
        return float(trade.quantity)
    price = trade.fill_price or trade.limit_price or trade.ask_price
    if price and price > 0 and trade.amount_usd and trade.amount_usd > 0:
        return float(trade.amount_usd) / float(price)
    return 0.0


def open_swing_shares(db: Session, *, ticker: str, manager_id: str) -> float | None:
    """Net shares from this bot's swing-entry buys minus later swing-exit sells.

    ``None`` when the database has no swing-entry buy for the ticker, so the
    caller must not sell the account's other shares.
    """
    symbol = ticker.upper()
    rows = db.execute(
        select(Trade, Tweet.text)
        .join(Tweet, Tweet.tweet_id == Trade.source_tweet_id)
        .where(Trade.ticker == symbol)
        .where(Trade.manager_id == manager_id)
        .where(Trade.status.in_(_EXECUTED))
        .order_by(Trade.created_at.asc())
    ).all()
    bought = 0.0
    sold = 0.0
    saw_entry = False
    for trade, text in rows:
        body = text or ""
        if trade.action == SignalAction.BUY and is_swing_entry_header(body):
            saw_entry = True
            bought += _shares(trade)
        elif trade.action == SignalAction.SELL and is_swing_exit_header(body):
            sold += _shares(trade)
    if not saw_entry:
        return None
    return max(0.0, bought - sold)
