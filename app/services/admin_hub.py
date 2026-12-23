"""Build dismissible admin-hub items for the dashboard."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.models.db_models import (
    AdminActionDismissal,
    ParsedSignal,
    PortfolioSyncReport,
    SignalAction,
    Trade,
    Tweet,
)
from app.models.schemas import AdminActionItem


def list_admin_actions(
    db: Session,
    *,
    limit: int = 40,
    reauth_snapshot: dict | None = None,
) -> list[AdminActionItem]:
    dismissed = set(db.execute(select(AdminActionDismissal.item_key)).scalars().all())
    items: list[AdminActionItem] = []

    if reauth_snapshot:
        status = str(reauth_snapshot.get("status") or "")
        # Only active reauth jobs — ignore stale prompt/code flags while idle.
        if status in {"awaiting_approval", "awaiting_code", "running"}:
            key = "rh_reauth"
            if key not in dismissed:
                detail = status
                if reauth_snapshot.get("code_needed"):
                    detail = f"{status}; code needed"
                elif reauth_snapshot.get("prompt_ready"):
                    detail = f"{status}; approve on phone"
                items.append(
                    AdminActionItem(
                        item_key=key,
                        kind="rh_reauth",
                        title="Robinhood reauth needed",
                        detail=detail,
                        primary="Confirm RH",
                        created_at=datetime.now(timezone.utc),
                    )
                )

    since = datetime.now(timezone.utc) - timedelta(days=7)
    failed_trades = db.execute(
        select(Trade)
        .where(Trade.status == "failed")
        .where(Trade.created_at >= since)
        .order_by(Trade.created_at.desc())
        .limit(limit)
    ).scalars().all()
    for trade in failed_trades:
        key = f"trade_failed:{trade.id}"
        if key in dismissed:
            continue
        items.append(
            AdminActionItem(
                item_key=key,
                kind="trade_failed",
                title=f"Failed {trade.action.value} {trade.ticker}",
                detail=(trade.error_message or trade.status)[:160],
                tweet_id=trade.source_tweet_id,
                signal_id=trade.parsed_signal_id,
                trade_id=trade.id,
                ticker=trade.ticker,
                action=trade.action.value,
                created_at=trade.created_at,
                primary="Open tweet",
            )
        )

    review_signals = db.execute(
        select(ParsedSignal)
        .options(selectinload(ParsedSignal.tweet))
        .where(ParsedSignal.needs_review.is_(True))
        .where(ParsedSignal.created_at >= since)
        .order_by(ParsedSignal.created_at.desc())
        .limit(limit)
    ).scalars().all()
    for signal in review_signals:
        key = f"needs_review:{signal.id}"
        if key in dismissed:
            continue
        items.append(
            AdminActionItem(
                item_key=key,
                kind="needs_review",
                title=f"Needs review: {signal.action.value} {signal.ticker or '?'}",
                detail=signal.review_reason,
                tweet_id=signal.source_tweet_id,
                signal_id=signal.id,
                ticker=signal.ticker,
                action=signal.action.value,
                created_at=signal.created_at,
                primary=(
                    "Confirm fill"
                    if signal.review_reason == "stopped_out_unmatched"
                    else "Fix leg"
                ),
            )
        )

    # Multi-leg tweets in the last week with a failed/rejected leg.
    recent_tweets = db.execute(
        select(Tweet)
        .options(selectinload(Tweet.parsed_signals).selectinload(ParsedSignal.trades))
        .where(Tweet.posted_at >= since)
        .order_by(Tweet.posted_at.desc())
        .limit(200)
    ).scalars().all()
    for tweet in recent_tweets:
        legs = [
            s
            for s in (tweet.parsed_signals or [])
            if s.action in {SignalAction.BUY, SignalAction.SELL}
        ]
        if len(legs) < 2:
            continue
        bad = []
        any_success = False
        for leg in legs:
            trades = list(leg.trades or [])
            if any(t.status not in {"failed", "cancelled", "canceled"} for t in trades):
                any_success = True
            if any(t.status == "failed" for t in trades):
                bad.append(f"{leg.action.value} {leg.ticker} failed")
            elif leg.rejection_reason:
                bad.append(f"{leg.action.value} {leg.ticker} rejected")
        # Only flag partial multi-legs when at least one leg traded and another failed/rejected.
        if not bad or not any_success:
            continue
        key = f"multi_leg_partial:{tweet.tweet_id}"
        if key in dismissed:
            continue
        items.append(
            AdminActionItem(
                item_key=key,
                kind="multi_leg_partial",
                title=f"Multi-leg issue ({len(legs)} legs)",
                detail="; ".join(bad)[:180],
                tweet_id=tweet.tweet_id,
                created_at=tweet.posted_at,
                primary="Open tweet",
            )
        )

    reports = db.execute(
        select(PortfolioSyncReport)
        .where(PortfolioSyncReport.complete.is_(True))
        .order_by(PortfolioSyncReport.created_at.desc())
        .limit(limit)
    ).scalars().all()
    for report in reports:
        try:
            trades = json.loads(report.trades_json or "[]")
        except json.JSONDecodeError:
            trades = []
        if not isinstance(trades, list) or not trades:
            continue
        key = f"portfolio_sync:{report.tweet_id}"
        if key in dismissed:
            continue
        items.append(
            AdminActionItem(
                item_key=key,
                kind="portfolio_sync",
                title="Portfolio update needs trades",
                detail=(report.detail or f"{len(trades)} trades")[:180],
                tweet_id=report.tweet_id,
                created_at=report.created_at,
                primary="Open tweet",
            )
        )

    items.sort(key=lambda item: item.created_at or datetime.min.replace(tzinfo=timezone.utc), reverse=True)
    return items[:limit]


def dismiss_admin_action(
    db: Session,
    item_key: str,
    *,
    dismissed_by: str = "dashboard",
) -> None:
    existing = db.execute(
        select(AdminActionDismissal).where(AdminActionDismissal.item_key == item_key)
    ).scalar_one_or_none()
    if existing is not None:
        return
    db.add(
        AdminActionDismissal(
            item_key=item_key,
            dismissed_by=dismissed_by,
        )
    )
    db.commit()
