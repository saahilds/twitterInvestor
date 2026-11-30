from __future__ import annotations

from datetime import datetime, timezone

from app.models.db_models import ParsedSignal, SignalAction, Trade, Tweet
from app.services.admin_hub import dismiss_admin_action, list_admin_actions


def test_admin_hub_lists_failed_trade_and_respects_dismiss(db_session) -> None:
    tweet = Tweet(
        tweet_id="hub-1",
        account="ck",
        text="Trade Sold $QCOM Opened $GOOGL",
        posted_at=datetime.now(timezone.utc),
    )
    db_session.add(tweet)
    db_session.flush()
    signal = ParsedSignal(
        tweet_pk=tweet.id,
        source_tweet_id="hub-1",
        ticker="QCOM",
        action=SignalAction.SELL,
        confidence=0.9,
        strength="strong",
        score=3,
        raw_text="Sold $QCOM",
        manager_id="individual",
    )
    db_session.add(signal)
    db_session.flush()
    trade = Trade(
        parsed_signal_id=signal.id,
        source_tweet_id="hub-1",
        ticker="QCOM",
        action=SignalAction.SELL,
        amount_usd=100.0,
        status="failed",
        simulation=False,
        error_message="broker_error",
        manager_id="individual",
    )
    db_session.add(trade)
    db_session.commit()

    items = list_admin_actions(db_session)
    keys = {item.item_key for item in items}
    assert f"trade_failed:{trade.id}" in keys

    dismiss_admin_action(db_session, f"trade_failed:{trade.id}")
    items_after = list_admin_actions(db_session)
    assert f"trade_failed:{trade.id}" not in {item.item_key for item in items_after}
