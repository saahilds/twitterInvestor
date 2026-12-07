from __future__ import annotations

import logging
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select

from app.config.account_managers import AccountManagerConfig
from app.config.settings import Settings
from app.models.db_models import ParsedSignal, SignalAction, Tweet
from app.models.schemas import BrokerOrderResult, IngestedTweet, RiskCheckResult, TradeSignal
from app.parsing.hybrid_signal_parser import HybridSignalParser
from app.risk.market_hours import (
    next_bot_active_open,
    next_extended_session_end_after,
    next_full_session_close_after,
)
from app.services.account_manager import (
    DEFERRED_EH_RETRY,
    DEFERRED_EXPIRED,
    DEFERRED_QUEUED,
    DEFERRED_RELEASED,
    QUEUED_FOR_EXTENDED_HOURS_RETRY,
    QUEUED_FOR_MARKET_OPEN,
    AccountManager,
)
from app.testing.risk_config import make_risk_config
from app.risk.risk_manager import RiskManager

ET = ZoneInfo("America/New_York")

NFLX_MULTI = """Trade

Hey guys,

Decided to hedge myself a bit here.

Added 
$NFLX
 with a 3% position at $67.23
Added 
$UBER
 with 2% at $71.60
Added 
$HOOD
 1% at $85.85.

Sold the 
$ALAB
 swing at $210.26.
"""


def test_nflx_multi_allocations_parsed() -> None:
    parser = HybridSignalParser(known_tickers=["NFLX", "UBER", "HOOD", "ALAB"])
    signals = parser.parse(NFLX_MULTI, source_tweet_id="alloc-1")
    by_ticker = {s.ticker: s for s in signals if s.action != SignalAction.IGNORE}
    assert by_ticker["NFLX"].action == SignalAction.BUY
    assert by_ticker["NFLX"].portfolio_allocation_pct == 3.0
    assert by_ticker["UBER"].action == SignalAction.BUY
    assert by_ticker["UBER"].portfolio_allocation_pct == 2.0
    assert by_ticker["HOOD"].action == SignalAction.BUY
    assert by_ticker["HOOD"].portfolio_allocation_pct == 1.0
    assert by_ticker["ALAB"].action == SignalAction.SELL
    assert by_ticker["ALAB"].sell_fraction == 1.0


def test_shared_buy_multi_keeps_per_ticker_allocations() -> None:
    """Shared BUY action must not copy the first % onto every cashtag."""
    text = """Trade

Added $NFLX with a 3% position at $67.23
Added $UBER with 2% at $71.60
Added $HOOD 1% at $85.85.
"""
    parser = HybridSignalParser(known_tickers=["NFLX", "UBER", "HOOD"])
    signals = parser.parse(text, source_tweet_id="alloc-shared")
    by_ticker = {s.ticker: s for s in signals if s.action != SignalAction.IGNORE}
    assert by_ticker["NFLX"].portfolio_allocation_pct == 3.0
    assert by_ticker["UBER"].portfolio_allocation_pct == 2.0
    assert by_ticker["HOOD"].portfolio_allocation_pct == 1.0


def test_upsize_from_to_allocates_delta() -> None:
    parser = HybridSignalParser(known_tickers=["NFLX", "UBER"])
    signals = parser.parse(
        "Trade\n\nUpsized $NFLX from 3% to 4% at $63.23\nUpsized $UBER from 2% to 3% at $69.73",
        source_tweet_id="upsize-delta",
    )
    by_ticker = {s.ticker: s for s in signals if s.action != SignalAction.IGNORE}
    assert by_ticker["NFLX"].portfolio_allocation_pct == 1.0
    assert by_ticker["UBER"].portfolio_allocation_pct == 1.0


@pytest.mark.asyncio
async def test_queued_release_restores_persisted_buy_conviction(session_factory) -> None:
    """Open release must reuse queue-time conviction, not re-infer from full tweet."""
    from app.parsing.buy_conviction import BuyConviction

    # Outside bot-active hours (Mon–Fri 7:00–20:00 ET); release on next weekday open.
    posted_at = datetime(2026, 11, 7, 12, 0, tzinfo=ET)  # Saturday
    open_at = datetime(2026, 11, 9, 7, 5, tzinfo=ET)  # Monday 7:05 AM bot-active
    risk = RiskManager(make_risk_config(trading_window_enabled=True, ck_portfolio_usd=10_000.0))
    broker = MagicMock()
    broker.buy_limit_at_ask = AsyncMock(
        return_value=BrokerOrderResult(
            status="simulated",
            order_id="sim-conv",
            simulation=True,
            quantity=1.0,
            raw_response={},
        )
    )
    settings = Settings(
        simulation_mode=True,
        enable_live_trading=False,
        broker_backend="mock",
        trading_window_enabled=True,
        defer_outside_market_hours=True,
        ck_portfolio_usd=10_000.0,
    )
    manager = AccountManager(
        config=AccountManagerConfig(id="individual", robinhood_account="individual"),
        settings=settings,
        broker=broker,
        risk_manager=risk,
        session_factory=session_factory,
        logger=logging.getLogger("test"),
    )
    with session_factory() as db:
        tweet = Tweet(
            tweet_id="conv-1",
            account="CKCapitalxx",
            text="Scaling in more $NFLX here",
            posted_at=posted_at,
            fetched_at=posted_at,
        )
        db.add(tweet)
        db.commit()
        db.refresh(tweet)
        tweet_pk = tweet.id

    signal = TradeSignal(
        source_tweet_id="conv-1",
        ticker="NFLX",
        action=SignalAction.BUY,
        raw_text="Scaling in more $NFLX here",
        confidence=0.9,
        strength="medium",
        score=4,
        buy_conviction=BuyConviction.RELOAD,
    )
    ingested = IngestedTweet(
        tweet_pk=tweet_pk,
        tweet_id="conv-1",
        account="CKCapitalxx",
        text=signal.raw_text,
        posted_at=posted_at,
        fetched_at=posted_at,
        is_reply=False,
        is_retweet=False,
    )
    queued = await manager.evaluate_and_execute(signal, ingested, as_of=posted_at)
    assert queued.rejection_reason == QUEUED_FOR_MARKET_OPEN
    with session_factory() as db:
        row = db.get(ParsedSignal, queued.parsed_signal_id)
        assert row is not None
        assert row.buy_conviction == BuyConviction.RELOAD.value

    assert await manager.release_queued_signals(now=open_at) == 1
    rebuilt = manager._trade_signal_from_parsed(queued.parsed_signal_id)
    assert rebuilt is not None
    assert rebuilt.buy_conviction == BuyConviction.RELOAD


@pytest.mark.asyncio
async def test_weekend_gap_queues_for_tradable_open(session_factory) -> None:
    """Only the Fri 8 PM–Sun 8 PM gap queues; premarket/AH place in-session."""
    posted_at = datetime(2026, 11, 7, 12, 0, tzinfo=ET)  # Saturday
    risk = RiskManager(make_risk_config(trading_window_enabled=True))
    settings = Settings(
        simulation_mode=True,
        enable_live_trading=False,
        broker_backend="mock",
        trading_window_enabled=True,
        defer_outside_market_hours=True,
        ck_portfolio_usd=10_000.0,
    )
    manager = AccountManager(
        config=AccountManagerConfig(id="individual", robinhood_account="individual"),
        settings=settings,
        broker=MagicMock(),
        risk_manager=risk,
        session_factory=session_factory,
        logger=logging.getLogger("test"),
    )

    with session_factory() as db:
        tweet = Tweet(
            tweet_id="weekend-1",
            account="CKCapitalxx",
            text="Added $NFLX with a 3% position at $67.23",
            posted_at=posted_at,
            fetched_at=posted_at,
        )
        db.add(tweet)
        db.commit()
        db.refresh(tweet)
        tweet_pk = tweet.id

    ingested = IngestedTweet(
        tweet_pk=tweet_pk,
        tweet_id="weekend-1",
        account="CKCapitalxx",
        text="Added $NFLX with a 3% position at $67.23",
        posted_at=posted_at,
        fetched_at=posted_at,
        is_reply=False,
        is_retweet=False,
    )
    signal = TradeSignal(
        source_tweet_id="weekend-1",
        ticker="NFLX",
        action=SignalAction.BUY,
        raw_text="Added $NFLX with a 3% position at $67.23",
        portfolio_allocation_pct=3.0,
        confidence=0.8,
        strength="medium",
        score=3,
    )

    result = await manager.evaluate_and_execute(signal, ingested, as_of=posted_at)
    assert result.allowed is False
    assert result.rejection_reason == QUEUED_FOR_MARKET_OPEN

    with session_factory() as db:
        row = db.execute(select(ParsedSignal).where(ParsedSignal.id == result.parsed_signal_id)).scalar_one()
        assert row.deferred_status == DEFERRED_QUEUED
        assert row.portfolio_allocation_pct == 3.0
        assert row.deferred_expires_at is not None
        expected_expiry = next_extended_session_end_after(
            next_bot_active_open(posted_at)
        ).astimezone(timezone.utc)
        got = row.deferred_expires_at
        if got.tzinfo is None:
            got = got.replace(tzinfo=timezone.utc)
        assert got.astimezone(timezone.utc) == expected_expiry


@pytest.mark.asyncio
async def test_queued_signal_releases_at_open(session_factory) -> None:
    posted_at = datetime(2026, 11, 7, 12, 0, tzinfo=ET)  # Saturday
    open_at = datetime(2026, 11, 9, 7, 5, tzinfo=ET)  # Monday 7:05 AM bot-active
    risk = RiskManager(make_risk_config(trading_window_enabled=True, ck_portfolio_usd=10_000.0))
    broker = MagicMock()
    broker.buy_limit_at_ask = AsyncMock(
        return_value=BrokerOrderResult(
            status="simulated",
            order_id="sim-open",
            simulation=True,
            quantity=1.0,
            raw_response={},
        )
    )
    settings = Settings(
        simulation_mode=True,
        enable_live_trading=False,
        broker_backend="mock",
        trading_window_enabled=True,
        defer_outside_market_hours=True,
        order_execution_mode="limit_at_ask",
        ck_portfolio_usd=10_000.0,
    )
    manager = AccountManager(
        config=AccountManagerConfig(id="individual", robinhood_account="individual"),
        settings=settings,
        broker=broker,
        risk_manager=risk,
        session_factory=session_factory,
        logger=logging.getLogger("test"),
    )

    with session_factory() as db:
        tweet = Tweet(
            tweet_id="premarket-2",
            account="CKCapitalxx",
            text="Added $NFLX with a 3% position at $67.23",
            posted_at=posted_at,
            fetched_at=posted_at,
        )
        db.add(tweet)
        db.commit()
        db.refresh(tweet)
        tweet_pk = tweet.id

    ingested = IngestedTweet(
        tweet_pk=tweet_pk,
        tweet_id="premarket-2",
        account="CKCapitalxx",
        text="Added $NFLX with a 3% position at $67.23",
        posted_at=posted_at,
        fetched_at=posted_at,
        is_reply=False,
        is_retweet=False,
    )
    signal = TradeSignal(
        source_tweet_id="premarket-2",
        ticker="NFLX",
        action=SignalAction.BUY,
        raw_text="Added $NFLX with a 3% position at $67.23",
        portfolio_allocation_pct=3.0,
        confidence=0.9,
        strength="medium",
        score=4,
    )
    queued = await manager.evaluate_and_execute(signal, ingested, as_of=posted_at)
    assert queued.rejection_reason == QUEUED_FOR_MARKET_OPEN

    handled = await manager.release_queued_signals(now=open_at)
    assert handled == 1
    broker.buy_limit_at_ask.assert_awaited()

    with session_factory() as db:
        row = db.get(ParsedSignal, queued.parsed_signal_id)
        assert row is not None
        assert row.deferred_status == DEFERRED_RELEASED
        assert row.rejection_reason is None


@pytest.mark.asyncio
async def test_queued_signal_expires_after_session(session_factory) -> None:
    posted_at = datetime(2026, 11, 7, 12, 0, tzinfo=ET)  # Saturday
    after_expiry = datetime(2026, 11, 9, 16, 1, tzinfo=ET)  # Monday after RTH close
    risk = MagicMock()
    risk.evaluate.return_value = RiskCheckResult(allowed=False, reason="outside_market_hours")
    settings = Settings(
        simulation_mode=True,
        enable_live_trading=False,
        broker_backend="mock",
        trading_window_enabled=True,
        defer_outside_market_hours=True,
        ck_portfolio_usd=10_000.0,
    )
    manager = AccountManager(
        config=AccountManagerConfig(id="individual", robinhood_account="individual"),
        settings=settings,
        broker=MagicMock(),
        risk_manager=risk,
        session_factory=session_factory,
        logger=logging.getLogger("test"),
    )

    with session_factory() as db:
        tweet = Tweet(
            tweet_id="premarket-3",
            account="CKCapitalxx",
            text="Added $UBER with 2% at $71.60",
            posted_at=posted_at,
            fetched_at=posted_at,
        )
        db.add(tweet)
        db.commit()
        db.refresh(tweet)
        tweet_pk = tweet.id

    ingested = IngestedTweet(
        tweet_pk=tweet_pk,
        tweet_id="premarket-3",
        account="CKCapitalxx",
        text="Added $UBER with 2% at $71.60",
        posted_at=posted_at,
        fetched_at=posted_at,
        is_reply=False,
        is_retweet=False,
    )
    signal = TradeSignal(
        source_tweet_id="premarket-3",
        ticker="UBER",
        action=SignalAction.BUY,
        raw_text="Added $UBER with 2% at $71.60",
        portfolio_allocation_pct=2.0,
    )
    queued = await manager.evaluate_and_execute(signal, ingested, as_of=posted_at)
    assert queued.rejection_reason == QUEUED_FOR_MARKET_OPEN
    # Pin an elapsed TTL so release expires instead of placing.
    with session_factory() as db:
        row = db.get(ParsedSignal, queued.parsed_signal_id)
        assert row is not None
        row.deferred_expires_at = next_full_session_close_after(posted_at).astimezone(
            timezone.utc
        )
        db.commit()
    handled = await manager.release_queued_signals(now=after_expiry)
    assert handled == 1

    with session_factory() as db:
        row = db.get(ParsedSignal, queued.parsed_signal_id)
        assert row is not None
        assert row.deferred_status == DEFERRED_EXPIRED
        assert row.rejection_reason == "deferred_expired"


@pytest.mark.asyncio
async def test_day_hard_fail_queues_extended_hours_retry(session_factory) -> None:
    """RTH day place that hard-fails is retried once after the close (EH)."""
    open_at = datetime(2026, 11, 5, 10, 0, tzinfo=ET)
    after_hours = datetime(2026, 11, 5, 17, 0, tzinfo=ET)
    risk = RiskManager(make_risk_config(trading_window_enabled=True, ck_portfolio_usd=10_000.0))
    broker = MagicMock()
    broker.buy_limit_at_ask = AsyncMock(
        side_effect=[
            BrokerOrderResult(
                status="failed",
                simulation=False,
                error_message="broker_reject_session",
                raw_response={"error": "broker_reject_session"},
            ),
            BrokerOrderResult(
                status="submitted",
                order_id="eh-1",
                simulation=False,
                quantity=1.0,
                raw_response={},
            ),
        ]
    )
    settings = Settings(
        simulation_mode=False,
        enable_live_trading=True,
        broker_backend="mock",
        trading_window_enabled=True,
        defer_outside_market_hours=True,
        order_extended_hours=True,
        order_execution_mode="limit_at_ask",
        ck_portfolio_usd=10_000.0,
    )
    manager = AccountManager(
        config=AccountManagerConfig(id="individual", robinhood_account="individual"),
        settings=settings,
        broker=broker,
        risk_manager=risk,
        session_factory=session_factory,
        logger=logging.getLogger("test"),
    )

    with session_factory() as db:
        tweet = Tweet(
            tweet_id="rth-fail-1",
            account="CKCapitalxx",
            text="Added $NFLX with a 3% position at $67.23",
            posted_at=open_at,
            fetched_at=open_at,
        )
        db.add(tweet)
        db.commit()
        db.refresh(tweet)
        tweet_pk = tweet.id

    ingested = IngestedTweet(
        tweet_pk=tweet_pk,
        tweet_id="rth-fail-1",
        account="CKCapitalxx",
        text="Added $NFLX with a 3% position at $67.23",
        posted_at=open_at,
        fetched_at=open_at,
        is_reply=False,
        is_retweet=False,
    )
    signal = TradeSignal(
        source_tweet_id="rth-fail-1",
        ticker="NFLX",
        action=SignalAction.BUY,
        raw_text="Added $NFLX with a 3% position at $67.23",
        portfolio_allocation_pct=3.0,
        confidence=0.9,
        strength="medium",
        score=4,
    )

    day = await manager.evaluate_and_execute(signal, ingested, as_of=open_at)
    assert day.parsed_signal_id is not None
    assert day.trade_id is not None

    with session_factory() as db:
        row = db.get(ParsedSignal, day.parsed_signal_id)
        assert row is not None
        assert row.deferred_status == DEFERRED_EH_RETRY
        assert row.rejection_reason == QUEUED_FOR_EXTENDED_HOURS_RETRY
        # TTL is wall-clock (tonight/next EH end), not tweet-day close.
        assert row.deferred_expires_at is not None
        got = row.deferred_expires_at
        if got.tzinfo is None:
            got = got.replace(tzinfo=timezone.utc)
        wall_ttl = next_extended_session_end_after(datetime.now(timezone.utc)).astimezone(
            timezone.utc
        )
        assert got.astimezone(timezone.utc) == wall_ttl
        tweet_day_ttl = next_extended_session_end_after(open_at).astimezone(timezone.utc)
        if tweet_day_ttl != wall_ttl:
            assert got.astimezone(timezone.utc) != tweet_day_ttl

    # Still RTH — EH retry must not fire (RH rejects extendedHours during RTH).
    assert await manager.release_queued_signals(now=open_at) == 0

    handled = await manager.release_queued_signals(now=after_hours)
    assert handled == 1
    assert broker.buy_limit_at_ask.await_count == 2

    with session_factory() as db:
        row = db.get(ParsedSignal, day.parsed_signal_id)
        assert row is not None
        assert row.deferred_status == DEFERRED_RELEASED
        assert row.rejection_reason is None


@pytest.mark.asyncio
async def test_eh_retry_skips_overnight_all_day(session_factory) -> None:
    """Idle maintenance runs overnight; EH retry must wait for extended hours."""
    open_at = datetime(2026, 11, 5, 10, 0, tzinfo=ET)
    overnight = datetime(2026, 11, 5, 21, 0, tzinfo=ET)
    risk = RiskManager(make_risk_config(trading_window_enabled=True, ck_portfolio_usd=10_000.0))
    broker = MagicMock()
    broker.buy_limit_at_ask = AsyncMock(
        return_value=BrokerOrderResult(
            status="failed",
            simulation=False,
            error_message="broker_reject_session",
            raw_response={"error": "broker_reject_session"},
        )
    )
    settings = Settings(
        simulation_mode=False,
        enable_live_trading=True,
        broker_backend="mock",
        trading_window_enabled=True,
        defer_outside_market_hours=True,
        order_extended_hours=True,
        order_execution_mode="limit_at_ask",
        ck_portfolio_usd=10_000.0,
    )
    manager = AccountManager(
        config=AccountManagerConfig(id="individual", robinhood_account="individual"),
        settings=settings,
        broker=broker,
        risk_manager=risk,
        session_factory=session_factory,
        logger=logging.getLogger("test"),
    )

    with session_factory() as db:
        tweet = Tweet(
            tweet_id="overnight-eh-1",
            account="CKCapitalxx",
            text="Added $NFLX with a 3% position at $67.23",
            posted_at=open_at,
            fetched_at=open_at,
        )
        db.add(tweet)
        db.commit()
        db.refresh(tweet)
        tweet_pk = tweet.id

    ingested = IngestedTweet(
        tweet_pk=tweet_pk,
        tweet_id="overnight-eh-1",
        account="CKCapitalxx",
        text="Added $NFLX with a 3% position at $67.23",
        posted_at=open_at,
        fetched_at=open_at,
        is_reply=False,
        is_retweet=False,
    )
    signal = TradeSignal(
        source_tweet_id="overnight-eh-1",
        ticker="NFLX",
        action=SignalAction.BUY,
        raw_text="Added $NFLX with a 3% position at $67.23",
        portfolio_allocation_pct=3.0,
        confidence=0.9,
        strength="medium",
        score=4,
    )
    day = await manager.evaluate_and_execute(signal, ingested, as_of=open_at)
    assert day.parsed_signal_id is not None
    with session_factory() as db:
        row = db.get(ParsedSignal, day.parsed_signal_id)
        assert row is not None
        assert row.deferred_status == DEFERRED_EH_RETRY

    assert await manager.release_queued_signals(now=overnight) == 0
    broker.buy_limit_at_ask.assert_awaited_once()


@pytest.mark.asyncio
async def test_premarket_places_instead_of_queue(session_factory) -> None:
    """Inside bot-active extended hours, place immediately (do not defer)."""
    premarket = datetime(2026, 11, 5, 8, 0, tzinfo=ET)
    risk = RiskManager(make_risk_config(trading_window_enabled=True, ck_portfolio_usd=10_000.0))
    broker = MagicMock()
    broker.buy_limit_at_ask = AsyncMock(
        return_value=BrokerOrderResult(
            status="simulated",
            order_id="sim-pm",
            simulation=True,
            quantity=1.0,
            raw_response={},
        )
    )
    settings = Settings(
        simulation_mode=True,
        enable_live_trading=False,
        broker_backend="mock",
        trading_window_enabled=True,
        defer_outside_market_hours=True,
        order_execution_mode="limit_at_ask",
        ck_portfolio_usd=10_000.0,
    )
    manager = AccountManager(
        config=AccountManagerConfig(id="individual", robinhood_account="individual"),
        settings=settings,
        broker=broker,
        risk_manager=risk,
        session_factory=session_factory,
        logger=logging.getLogger("test"),
    )

    with session_factory() as db:
        tweet = Tweet(
            tweet_id="premarket-place-1",
            account="CKCapitalxx",
            text="Added $NFLX with a 3% position at $67.23",
            posted_at=premarket,
            fetched_at=premarket,
        )
        db.add(tweet)
        db.commit()
        db.refresh(tweet)
        tweet_pk = tweet.id

    ingested = IngestedTweet(
        tweet_pk=tweet_pk,
        tweet_id="premarket-place-1",
        account="CKCapitalxx",
        text="Added $NFLX with a 3% position at $67.23",
        posted_at=premarket,
        fetched_at=premarket,
        is_reply=False,
        is_retweet=False,
    )
    signal = TradeSignal(
        source_tweet_id="premarket-place-1",
        ticker="NFLX",
        action=SignalAction.BUY,
        raw_text="Added $NFLX with a 3% position at $67.23",
        portfolio_allocation_pct=3.0,
        confidence=0.9,
        strength="medium",
        score=4,
    )
    result = await manager.evaluate_and_execute(signal, ingested, as_of=premarket)
    assert result.allowed is True
    assert result.rejection_reason is None
    broker.buy_limit_at_ask.assert_awaited()


def test_eh_retry_skip_markers() -> None:
    from app.services.account_manager import _should_schedule_eh_retry

    assert (
        _should_schedule_eh_retry(
            BrokerOrderResult(
                status="failed",
                simulation=False,
                error_message="holding_unavailable_for_sell",
                raw_response={"error": "holding_unavailable_for_sell"},
            )
        )
        is False
    )
    assert (
        _should_schedule_eh_retry(
            BrokerOrderResult(
                status="failed",
                simulation=False,
                error_message="broker_reject_session",
            )
        )
        is True
    )
    # Submitted initially, then status sync says rejected — still schedule EH retry.
    assert (
        _should_schedule_eh_retry(
            BrokerOrderResult(
                status="submitted",
                simulation=False,
                order_id="abc",
                error_message=None,
            ),
            terminal_status="rejected",
        )
        is True
    )
