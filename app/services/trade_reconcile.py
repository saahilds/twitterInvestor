from __future__ import annotations

import logging

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.db_models import Trade, utc_now
from app.services.trade_status import TradeStatusSync, trade_is_terminal

_OPEN_STATUSES = frozenset(
    {
        "submitted",
        "open",
        "queued",
        "unconfirmed",
        "confirmed",
        "partially_filled",
    }
)


async def reconcile_open_trades(
    db: Session,
    sync: TradeStatusSync | None,
    *,
    logger: logging.Logger,
    manager_id: str | None = None,
    limit: int = 40,
) -> int:
    """Refresh stale open rows. A live row with no broker order id is not a holding."""
    stmt = (
        select(Trade)
        .where(Trade.simulation.is_(False))
        .where(Trade.status.in_(tuple(_OPEN_STATUSES)))
        .order_by(Trade.id.asc())
        .limit(limit)
    )
    if manager_id is not None:
        stmt = stmt.where(Trade.manager_id == manager_id)
    trades = db.execute(stmt).scalars().all()
    changed = 0
    for trade in trades:
        if not trade.broker_order_id:
            trade.status = "failed"
            trade.error_message = "missing_broker_order_id"
            trade.updated_at = utc_now()
            db.add(trade)
            changed += 1
            logger.info(
                "trade_marked_missing_broker_order",
                extra={
                    "event_type": "trade_status",
                    "trade_id": trade.id,
                    "ticker": trade.ticker,
                    "manager_id": trade.manager_id,
                },
            )
            continue
        if sync is None:
            continue
        before = trade.status
        await sync.refresh(db, trade)
        if trade.status != before or trade_is_terminal(trade.status):
            changed += 1
    if changed:
        db.commit()
    return changed
