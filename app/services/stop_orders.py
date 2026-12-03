"""Track resting stop-loss orders (paper + live) and confirm fills."""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.db_models import OpenStopOrder, utc_now


def find_open_stop(
    db: Session,
    *,
    manager_id: str,
    ticker: str,
) -> OpenStopOrder | None:
    return db.execute(
        select(OpenStopOrder)
        .where(OpenStopOrder.manager_id == manager_id)
        .where(OpenStopOrder.ticker == ticker.upper())
        .where(OpenStopOrder.status == "open")
        .order_by(OpenStopOrder.created_at.desc())
        .limit(1)
    ).scalar_one_or_none()


def record_open_stop(
    db: Session,
    *,
    manager_id: str,
    ticker: str,
    stop_price: float,
    quantity: float | None,
    sell_fraction: float | None,
    broker_order_id: str | None,
    simulation: bool,
    source_tweet_id: str | None,
    parsed_signal_id: int | None,
) -> OpenStopOrder:
    row = OpenStopOrder(
        manager_id=manager_id,
        ticker=ticker.upper(),
        stop_price=stop_price,
        quantity=quantity,
        sell_fraction=sell_fraction,
        broker_order_id=broker_order_id,
        status="open",
        simulation=simulation,
        source_tweet_id=source_tweet_id,
        parsed_signal_id=parsed_signal_id,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


def mark_stop_replaced(
    db: Session,
    existing: OpenStopOrder,
    *,
    replaced_by_id: int,
) -> None:
    existing.status = "replaced"
    existing.replaced_by_id = replaced_by_id
    existing.updated_at = utc_now()
    db.commit()


def mark_stop_filled(db: Session, existing: OpenStopOrder) -> None:
    existing.status = "filled"
    existing.updated_at = utc_now()
    db.commit()


def mark_stop_cancelled(db: Session, existing: OpenStopOrder) -> None:
    existing.status = "cancelled"
    existing.updated_at = utc_now()
    db.commit()
