from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.db_models import Trade
from app.portfolio.ledger import PortfolioLedger, TickerPosition, TradeLot, build_portfolio_ledger


def trade_lot_from_row(trade: Trade) -> TradeLot:
    return TradeLot(
        trade_id=trade.id,
        ticker=trade.ticker,
        action=trade.action,
        amount_usd=trade.amount_usd,
        quantity=trade.quantity,
        fill_price=trade.fill_price,
        limit_price=trade.limit_price,
        status=trade.status,
        simulation=trade.simulation,
        broker_order_id=trade.broker_order_id,
    )


def sleeve_ledger(
    db: Session,
    *,
    manager_id: str,
    include_simulation: bool,
) -> PortfolioLedger:
    trades = db.execute(
        select(Trade).where(Trade.manager_id == manager_id).order_by(Trade.id.asc())
    ).scalars().all()
    return build_portfolio_ledger(
        [trade_lot_from_row(trade) for trade in trades],
        include_simulation=include_simulation,
    )


def sleeve_position(
    db: Session,
    *,
    manager_id: str,
    ticker: str,
    include_simulation: bool,
) -> TickerPosition:
    return sleeve_ledger(
        db,
        manager_id=manager_id,
        include_simulation=include_simulation,
    ).position(ticker)
