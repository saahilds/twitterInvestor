from __future__ import annotations

from datetime import datetime, timezone

from app.models.db_models import ParsedSignal, SignalAction, Trade, Tweet
from app.models.schemas import TradeSignal
from app.risk.risk_manager import RiskManager
from app.testing.risk_config import make_risk_config


def test_admin_override_skips_duplicate_and_cooldown_guards(db_session) -> None:
    tweet = Tweet(
        tweet_id="ov-1",
        account="ck",
        text="Opened a 4% position in $GOOGL",
        posted_at=datetime.now(timezone.utc),
    )
    db_session.add(tweet)
    db_session.flush()
    signal_row = ParsedSignal(
        tweet_pk=tweet.id,
        source_tweet_id="ov-1",
        ticker="GOOGL",
        action=SignalAction.BUY,
        confidence=1.0,
        strength="strong",
        score=10,
        raw_text="Opened a 4% position in $GOOGL",
        manager_id="individual",
    )
    db_session.add(signal_row)
    db_session.flush()
    db_session.add(
        Trade(
            parsed_signal_id=signal_row.id,
            source_tweet_id="ov-1",
            ticker="GOOGL",
            action=SignalAction.BUY,
            amount_usd=50.0,
            status="failed",
            simulation=False,
            manager_id="individual",
        )
    )
    db_session.commit()

    manager = RiskManager(make_risk_config(trading_window_enabled=False))
    signal = TradeSignal(
        source_tweet_id="ov-1",
        ticker="GOOGL",
        action=SignalAction.BUY,
        confidence=1.0,
        raw_text="Opened a 4% position in $GOOGL",
        portfolio_allocation_pct=4.0,
    )

    blocked = manager.evaluate(
        signal,
        db_session,
        manager_id="individual",
        cash_available_usd=10_000.0,
        portfolio_value_usd=10_000.0,
    )
    assert blocked.allowed is False
    assert blocked.reason.startswith("duplicate_") or blocked.reason.startswith("cooldown_")

    allowed = manager.evaluate(
        signal,
        db_session,
        manager_id="individual",
        cash_available_usd=10_000.0,
        portfolio_value_usd=10_000.0,
        admin_override=True,
    )
    assert allowed.allowed is True
