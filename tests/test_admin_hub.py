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


def test_admin_hub_ignores_idle_reauth_and_untouched_multi_leg(db_session) -> None:
    tweet = Tweet(
        tweet_id="hub-2",
        account="ck",
        text="Trade Sold $QCOM Opened $GOOGL",
        posted_at=datetime.now(timezone.utc),
    )
    db_session.add(tweet)
    db_session.flush()
    for ticker, action in (("QCOM", SignalAction.SELL), ("GOOGL", SignalAction.BUY)):
        db_session.add(
            ParsedSignal(
                tweet_pk=tweet.id,
                source_tweet_id="hub-2",
                ticker=ticker,
                action=action,
                confidence=0.9,
                strength="strong",
                score=3,
                raw_text=f"{action.value} ${ticker}",
                manager_id="individual",
            )
        )
    db_session.commit()

    items = list_admin_actions(
        db_session,
        reauth_snapshot={"status": "idle", "prompt_ready": True, "code_needed": False},
    )
    kinds = {item.kind for item in items}
    assert "rh_reauth" not in kinds
    assert "multi_leg_partial" not in kinds


def test_admin_hub_flags_partial_when_one_leg_succeeds_and_one_fails(db_session) -> None:
    tweet = Tweet(
        tweet_id="hub-3",
        account="ck",
        text="Trade Sold $QCOM Opened $GOOGL",
        posted_at=datetime.now(timezone.utc),
    )
    db_session.add(tweet)
    db_session.flush()
    sell = ParsedSignal(
        tweet_pk=tweet.id,
        source_tweet_id="hub-3",
        ticker="QCOM",
        action=SignalAction.SELL,
        confidence=0.9,
        strength="strong",
        score=3,
        raw_text="Sold $QCOM",
        manager_id="individual",
    )
    buy = ParsedSignal(
        tweet_pk=tweet.id,
        source_tweet_id="hub-3",
        ticker="GOOGL",
        action=SignalAction.BUY,
        confidence=0.9,
        strength="strong",
        score=3,
        raw_text="Opened $GOOGL",
        manager_id="individual",
        rejection_reason="insufficient_cash",
    )
    db_session.add_all([sell, buy])
    db_session.flush()
    db_session.add(
        Trade(
            parsed_signal_id=sell.id,
            source_tweet_id="hub-3",
            ticker="QCOM",
            action=SignalAction.SELL,
            amount_usd=100.0,
            status="filled",
            simulation=False,
            manager_id="individual",
        )
    )
    db_session.commit()

    items = list_admin_actions(db_session)
    assert any(item.item_key == "multi_leg_partial:hub-3" for item in items)
