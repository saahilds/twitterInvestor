"""Dec 10 tweet shapes: X chrome, swing headers, fractions, and swing-exit sizing."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from app.config.account_managers import AccountManagerConfig
from app.config.settings import Settings
from app.execution.holdings import BrokerHolding
from app.execution.mock_broker import MockBroker
from app.ingestion.clients import _row_to_tweet
from app.models.db_models import ParsedSignal, SignalAction, Trade, Tweet
from app.models.schemas import IngestedTweet, TradeSignal
from app.parsing.hybrid_signal_parser import HybridSignalParser
from app.parsing.sell_fraction import infer_sell_fraction
from app.parsing.signal_segments import bare_equity_tickers
from app.parsing.trade_header import TradeHeaderKind, classify_trade_header, has_trade_header
from app.risk.risk_manager import RiskManager
from app.services.account_manager import AccountManager
from app.testing.risk_config import make_risk_config

CHROME = "CK Capital\n@CKCapitalxx\n31s\nSubscribers\n"

SWING_ENTRY = CHROME + "🚨Swing trade🚨\nGrabbed a 2% position in $NVDA at the open."
CUT_THIRD = (
    CHROME
    + "🚨Trade🚨\nGoing to cut 1/3 of my $SQQQ at $48.80 locking up 5% gains here. "
    "Is now a 2% position. Holding the rest for now."
)
UPSIZE = CHROME + "🚨Trade🚨\nUpsized my $MSFT after the print."
SWING_EXIT = (
    CHROME
    + "🚨Swing Trade Exit🚨\nSold off the $NVDA I added this morning for a small gain. "
    "It was an in and out trade with a small position."
)
OPTIONS = CHROME + "🚨Options Trade🚨\nGrabbed $NVDA calls for Friday."
REPOST = "CK Capital\n@CKCapitalxx\nReposted\nOther Name\n@other\n🚨Trade🚨 Buying $NVDA"


def _parser() -> HybridSignalParser:
    return HybridSignalParser(known_tickers=["AAPL"])


def _trade(signal):
    assert signal is not None
    return signal


def test_chrome_prefix_still_sees_trade_and_swing_headers() -> None:
    assert has_trade_header(SWING_ENTRY)
    assert classify_trade_header(SWING_ENTRY) == TradeHeaderKind.SWING
    assert has_trade_header(CUT_THIRD)
    assert classify_trade_header(SWING_EXIT) == TradeHeaderKind.SWING_EXIT
    assert not has_trade_header(OPTIONS)
    assert classify_trade_header(OPTIONS) == TradeHeaderKind.OPTIONS
    assert not has_trade_header(REPOST)
    assert has_trade_header("🚨 Swing Trade Exit🚨\nSold $NVDA")
    assert has_trade_header("🚨Swing trade🚨 Grabbed $NVDA")


def test_scraper_strips_own_chrome_and_keeps_reposts() -> None:
    own = _row_to_tweet(
        {
            "href": "/CKCapitalxx/status/1",
            "datetime": "2026-12-10T20:00:00Z",
            "text": SWING_ENTRY,
            "isReply": False,
            "isRetweet": False,
        }
    )
    assert own is not None
    assert own.text.startswith("🚨Swing trade🚨")
    repost = _row_to_tweet(
        {
            "href": "/CKCapitalxx/status/2",
            "datetime": "2026-12-10T20:00:00Z",
            "text": REPOST,
            "isReply": False,
            "isRetweet": True,
        }
    )
    assert repost is not None
    assert repost.text.startswith("CK Capital")


def test_swing_entry_is_a_two_percent_buy() -> None:
    signal = _trade(
        next(
            signal
            for signal in _parser().parse(SWING_ENTRY, source_tweet_id="swing-in")
            if signal.ticker == "NVDA"
        )
    )
    assert signal.action == SignalAction.BUY
    assert signal.portfolio_allocation_pct == 2.0
    assert signal.swing_exit is False


def test_cut_one_third_is_not_a_full_sell() -> None:
    assert infer_sell_fraction("cut 1/3 of my $SQQQ") == pytest.approx(1 / 3)
    assert infer_sell_fraction("cut 1/2") == pytest.approx(0.5)
    assert infer_sell_fraction("cut 2/3") == pytest.approx(2 / 3)
    assert infer_sell_fraction("cut 3/4") == pytest.approx(0.75)
    signal = _trade(
        next(
            signal
            for signal in _parser().parse(CUT_THIRD, source_tweet_id="sqqq")
            if signal.ticker == "SQQQ"
        )
    )
    assert signal.action == SignalAction.SELL
    assert signal.sell_fraction == pytest.approx(1 / 3)


def test_upsized_msft_stays_a_buy() -> None:
    signal = _trade(
        next(
            signal
            for signal in _parser().parse(UPSIZE, source_tweet_id="msft")
            if signal.ticker == "MSFT"
        )
    )
    assert signal.action == SignalAction.BUY


def test_swing_exit_stays_a_sell_despite_later_buy_words() -> None:
    signal = _trade(
        next(
            signal
            for signal in _parser().parse(SWING_EXIT, source_tweet_id="swing-out")
            if signal.ticker == "NVDA"
        )
    )
    assert signal.action == SignalAction.SELL
    assert signal.swing_exit is True
    assert signal.sell_fraction == pytest.approx(1.0)


def test_options_header_is_ignored() -> None:
    signals = _parser().parse(OPTIONS, source_tweet_id="opts")
    assert signals
    assert all(signal.action == SignalAction.IGNORE for signal in signals)


def test_macro_acronyms_are_not_bare_tickers() -> None:
    text = "🚨Trade🚨 CPI EMA RR CFO DCA IPO AX NSA DOWN CNN ahead of the print"
    assert bare_equity_tickers(text) == []
    signals = _parser().parse(text, source_tweet_id="noise")
    assert not any(
        signal.ticker in {"CPI", "EMA", "RR", "CFO", "DCA", "IPO", "AX", "NSA", "DOWN", "CNN"}
        and signal.action != SignalAction.IGNORE
        for signal in signals
    )


class _HoldingBroker(MockBroker):
    def __init__(self, holding: BrokerHolding) -> None:
        self._holding = holding
        self.sold: list[float] = []

    def get_holding(self, ticker: str):
        if ticker.upper() == self._holding.ticker:
            return self._holding, None
        return None, None

    async def sell_market(self, ticker: str, quantity: float, *, amount_usd: float | None = None):
        self.sold.append(quantity)
        return await super().sell_market(ticker, quantity, amount_usd=amount_usd)


def _manager(session_factory, broker):
    settings = Settings(
        simulation_mode=True,
        enable_live_trading=False,
        trading_window_enabled=False,
        broker_backend="mock",
        defer_outside_market_hours=False,
        ck_portfolio_usd=5000,
    )
    return AccountManager(
        config=AccountManagerConfig(id="individual", robinhood_account="individual"),
        settings=settings,
        broker=broker,
        risk_manager=RiskManager(
            make_risk_config(
                trading_window_enabled=False,
                cooldown_seconds=0,
                duplicate_window_seconds=0,
                max_sell_notional_pct=100,
                ck_portfolio_usd=5000,
            )
        ),
        session_factory=session_factory,
        logger=logging.getLogger("test"),
    )


def _seed_swing_buy(session_factory, *, quantity: float) -> None:
    now = datetime.now(timezone.utc) - timedelta(days=1)
    with session_factory() as db:
        tweet = Tweet(
            tweet_id="swing-buy",
            account="CKCapitalxx",
            text="🚨Swing trade🚨\nGrabbed a 2% position in $NVDA.",
            posted_at=now,
            fetched_at=now,
        )
        db.add(tweet)
        db.flush()
        signal = ParsedSignal(
            tweet_pk=tweet.id,
            source_tweet_id=tweet.tweet_id,
            ticker="NVDA",
            action=SignalAction.BUY,
            confidence=0.9,
            raw_text=tweet.text,
            manager_id="individual",
        )
        db.add(signal)
        db.flush()
        db.add(
            Trade(
                parsed_signal_id=signal.id,
                source_tweet_id=tweet.tweet_id,
                ticker="NVDA",
                action=SignalAction.BUY,
                amount_usd=100,
                quantity=quantity,
                status="filled",
                simulation=False,
                broker_order_id="swing-buy-1",
                fill_price=50,
                manager_id="individual",
                created_at=now,
            )
        )
        db.commit()


def _exit_signal() -> TradeSignal:
    return next(
        signal
        for signal in _parser().parse(SWING_EXIT, source_tweet_id="swing-exit")
        if signal.ticker == "NVDA"
    )


def _ingested() -> IngestedTweet:
    now = datetime.now(timezone.utc)
    return IngestedTweet(
        tweet_pk=1,
        tweet_id="swing-exit",
        account="CKCapitalxx",
        text=SWING_EXIT,
        posted_at=now,
        fetched_at=now,
        is_reply=False,
        is_retweet=False,
    )


async def test_swing_exit_sells_only_the_bot_swing_lot(session_factory) -> None:
    _seed_swing_buy(session_factory, quantity=2)
    holding = BrokerHolding(
        ticker="NVDA",
        quantity=100,
        average_cost=40,
        last_price=50,
        market_value=5000,
        cost_basis=4000,
        unrealized_pnl=1000,
        unrealized_pnl_pct=25,
    )
    broker = _HoldingBroker(holding)
    manager = _manager(session_factory, broker)
    # The exit tweet must exist so the held/trade rows can point at it.
    now = datetime.now(timezone.utc)
    with session_factory() as db:
        db.add(
            Tweet(
                tweet_id="swing-exit",
                account="CKCapitalxx",
                text=SWING_EXIT,
                posted_at=now,
                fetched_at=now,
            )
        )
        db.commit()
        ingested_id = db.execute(select(Tweet).where(Tweet.tweet_id == "swing-exit")).scalar_one().id
    ingested = _ingested()
    ingested.tweet_pk = ingested_id
    result = await manager.evaluate_and_execute(_exit_signal(), ingested)
    assert result.allowed
    assert broker.sold
    assert broker.sold[0] == pytest.approx(2)
    assert broker.sold[0] < holding.quantity


async def test_swing_exit_without_a_bot_buy_is_held(session_factory) -> None:
    events: list[str] = []

    class Hook:
        enabled = True

        def emit(self, event_type, details, **kwargs):  # noqa: ANN001
            events.append(event_type)

    holding = BrokerHolding(
        ticker="NVDA",
        quantity=100,
        average_cost=40,
        last_price=50,
        market_value=5000,
        cost_basis=4000,
        unrealized_pnl=1000,
        unrealized_pnl_pct=25,
    )
    broker = _HoldingBroker(holding)
    manager = _manager(session_factory, broker)
    manager.grokbot_webhook = Hook()
    now = datetime.now(timezone.utc)
    with session_factory() as db:
        db.add(
            Tweet(
                tweet_id="swing-exit",
                account="CKCapitalxx",
                text=SWING_EXIT,
                posted_at=now,
                fetched_at=now,
            )
        )
        db.commit()
        ingested_id = db.execute(select(Tweet).where(Tweet.tweet_id == "swing-exit")).scalar_one().id
    ingested = _ingested()
    ingested.tweet_pk = ingested_id
    result = await manager.evaluate_and_execute(_exit_signal(), ingested)
    assert result.allowed is False
    assert result.rejection_reason == "swing_exit_unmatched"
    assert broker.sold == []
    assert events == ["uncertain_tweet"]
    with session_factory() as db:
        row = db.execute(
            select(ParsedSignal).where(ParsedSignal.source_tweet_id == "swing-exit")
        ).scalar_one()
        assert row.rejection_reason == "swing_exit_unmatched"
        assert row.needs_review is True
