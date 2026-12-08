from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock

from sqlalchemy import select

from app.config.account_managers import AccountManagerConfig
from app.config.settings import Settings
from app.execution.mock_broker import MockBroker
from app.ingestion.service import TweetIngestionService
from app.models.db_models import ParsedSignal, SignalAction, Trade, Tweet
from app.models.schemas import IngestedTweet, TradeSignal
from app.risk.risk_manager import RiskManager
from app.services.account_manager import AccountManager
from app.services.uncertain_tweets import HELD_FOR_SUPERVISOR
from app.services.worker import BotOrchestrator
from app.testing.risk_config import make_risk_config
from app.parsing.hybrid_signal_parser import HybridSignalParser
from app.parsing.ml_action_classifier import ActionPrediction
from app.services.grokbot_webhook import GrokbotWebhook
from app.services.uncertain_tweets import is_uncertain_signal


def test_webhook_disabled_when_url_missing() -> None:
    calls: list[bytes] = []

    def transport(url, body, headers, timeout):  # noqa: ANN001
        calls.append(body)
        return True

    hook = GrokbotWebhook(url=None, secret="x", background=False, transport=transport)
    hook.emit("bot_started", {"text": "up"})
    assert calls == []


def test_webhook_dedupes_until_state_clears() -> None:
    calls: list[bytes] = []

    def transport(url, body, headers, timeout):  # noqa: ANN001
        calls.append(body)
        assert headers["Authorization"] == "Bearer secret"
        assert headers["Content-Type"] == "application/json"
        return True

    hook = GrokbotWebhook(
        url="https://supervisor.example/hook",
        secret="secret",
        background=False,
        transport=transport,
        sleeper=lambda _seconds: None,
    )
    hook.emit("uncertain_tweet", {"tweet_id": "1"}, dedupe_key="uncertain_tweet:1")
    hook.emit("uncertain_tweet", {"tweet_id": "1"}, dedupe_key="uncertain_tweet:1")
    hook.emit("x_feed_down", {"error": "down"}, dedupe_key="x_feed_down", clear_keys=("x_feed_recovered",))
    hook.emit("x_feed_down", {"error": "down"}, dedupe_key="x_feed_down")
    assert len(calls) == 2
    hook.emit(
        "x_feed_recovered",
        {"text": "back"},
        dedupe_key="x_feed_recovered",
        clear_keys=("x_feed_down", "x_login_required"),
    )
    hook.emit("x_feed_down", {"error": "down-again"}, dedupe_key="x_feed_down", clear_keys=("x_feed_recovered",))
    assert len(calls) == 4
    assert b'"event_type": "uncertain_tweet"' in calls[0]
    assert b'"host":' in calls[0]
    assert b'"ts":' in calls[0]


def test_webhook_emit_does_not_block_caller() -> None:
    started = threading.Event()
    release = threading.Event()

    def transport(url, body, headers, timeout):  # noqa: ANN001
        started.set()
        assert release.wait(2)
        return True

    hook = GrokbotWebhook(
        url="https://supervisor.example/hook",
        secret="secret",
        background=True,
        transport=transport,
        sleeper=lambda _seconds: None,
    )
    began = time.monotonic()
    hook.emit("bot_started", {"text": "up"}, dedupe_key="bot_started")
    assert time.monotonic() - began < 0.5
    assert started.wait(1)
    release.set()


def test_webhook_failure_is_logged_not_raised() -> None:
    def transport(url, body, headers, timeout):  # noqa: ANN001
        raise OSError("down")

    hook = GrokbotWebhook(
        url="https://supervisor.example/hook",
        secret="secret",
        background=False,
        transport=transport,
        sleeper=lambda _seconds: None,
        retries=1,
        logger=logging.getLogger("test"),
    )
    hook.emit("worker_error", {"error": "boom"}, dedupe_key="worker_error:x")


def test_below_non_header_confidence_is_uncertain_and_not_traded() -> None:
    classifier = MagicMock()
    classifier.predict.return_value = ActionPrediction(
        action=SignalAction.BUY,
        confidence=0.55,
        margin=0.2,
    )
    parser = HybridSignalParser(
        known_tickers=["XYZ"],
        action_classifier=classifier,
        keyword_clear_score=99,
        ml_min_confidence=0.35,
        ml_min_margin=0.05,
        non_header_min_confidence=0.90,
    )
    signal = parser.parse("I bought $XYZ here for the swing", source_tweet_id="low")[0]
    assert signal.action == SignalAction.IGNORE
    assert is_uncertain_signal(signal)
    assert signal.uncertain_reason == "below_non_header_confidence"
    assert signal.candidate_action == SignalAction.BUY
    assert signal.candidate_confidence is not None
    assert signal.candidate_confidence < 0.90


def test_confident_ignore_is_not_uncertain() -> None:
    parser = HybridSignalParser(known_tickers=["NVDA"])
    signal = parser.parse("Nice weather, no trade today.", source_tweet_id="chat")[0]
    assert signal.action == SignalAction.IGNORE
    assert not is_uncertain_signal(signal)


def test_options_language_is_not_uncertain() -> None:
    parser = HybridSignalParser(known_tickers=["NVDA"])
    signal = parser.parse("Added some $NVDA $150 Puts expiring on Friday", source_tweet_id="opt")[0]
    assert signal.action == SignalAction.IGNORE
    assert not is_uncertain_signal(signal)


def test_trade_header_low_confidence_is_uncertain() -> None:
    signal = TradeSignal(
        source_tweet_id="hdr",
        ticker="XYZ",
        action=SignalAction.BUY,
        confidence=0.41,
        raw_text="Trade $XYZ",
        needs_review=True,
        review_reason="trade_header_low_conf",
    )
    assert is_uncertain_signal(signal)


class _LoginClient:
    def __init__(self) -> None:
        self.calls = 0

    async def fetch_recent_tweets(self, account: str, limit: int = 20):  # noqa: ANN001
        self.calls += 1
        raise RuntimeError("x_login_required: the saved X session is logged out")


async def test_x_login_required_is_one_event_not_every_poll(session_factory) -> None:
    events: list[str] = []

    class Hook:
        enabled = True

        def emit(self, event_type, details, *, dedupe_key=None, clear_keys=()):  # noqa: ANN001
            events.append(event_type)

    service = TweetIngestionService(
        twitter_client=_LoginClient(),
        session_factory=session_factory,
        target_account="CKCapitalxx",
        fetch_limit=5,
        ignore_replies=True,
        ignore_retweets=True,
        logger=logging.getLogger("test"),
        feed_down_after_failures=2,
    )
    service.grokbot_webhook = Hook()

    for _ in range(4):
        await service.poll()
    assert events.count("x_login_required") == 1
    assert events.count("x_feed_down") == 1


class _CountingBroker(MockBroker):
    def __init__(self) -> None:
        self.buys = 0

    async def buy_limit_at_ask(self, ticker: str, amount_usd: float):
        self.buys += 1
        return await super().buy_limit_at_ask(ticker, amount_usd)


class _RecordingHook:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict]] = []
        self.enabled = True

    def emit(self, event_type, details, *, dedupe_key=None, clear_keys=()):  # noqa: ANN001
        self.events.append((event_type, details))

    def clear_prefix(self, prefix: str) -> None:
        return None


def _orchestrator(session_factory, broker, parser, hook):
    settings = Settings(
        simulation_mode=True,
        enable_live_trading=False,
        trading_window_enabled=False,
        broker_backend="mock",
        defer_outside_market_hours=False,
    )
    manager = AccountManager(
        config=AccountManagerConfig(id="individual", robinhood_account="individual"),
        settings=settings,
        broker=broker,
        risk_manager=RiskManager(make_risk_config(trading_window_enabled=False, cooldown_seconds=0)),
        session_factory=session_factory,
        logger=logging.getLogger("test"),
    )
    return BotOrchestrator(
        settings=settings,
        ingestion_service=MagicMock(),
        parser=parser,
        managers=[manager],
        session_factory=session_factory,
        audit_logger=MagicMock(),
        logger=logging.getLogger("test"),
        grokbot_webhook=hook,
    )


def _seed_tweet(session_factory, tweet_id: str, text: str) -> IngestedTweet:
    now = datetime.now(timezone.utc)
    with session_factory() as db:
        row = Tweet(
            tweet_id=tweet_id,
            account="CKCapitalxx",
            text=text,
            posted_at=now,
            fetched_at=now,
        )
        db.add(row)
        db.commit()
        db.refresh(row)
        return IngestedTweet(
            tweet_pk=row.id,
            tweet_id=row.tweet_id,
            account=row.account,
            text=row.text,
            posted_at=row.posted_at,
            fetched_at=row.fetched_at,
            is_reply=False,
            is_retweet=False,
        )


async def test_low_confidence_trade_header_is_held_not_traded(session_factory) -> None:
    broker = _CountingBroker()
    hook = _RecordingHook()
    tweet = _seed_tweet(session_factory, "hold-1", "Trade\n$XYZ looking interesting")
    signal = TradeSignal(
        source_tweet_id="hold-1",
        ticker="XYZ",
        action=SignalAction.BUY,
        confidence=0.41,
        raw_text=tweet.text,
        needs_review=True,
        review_reason="trade_header_low_conf",
    )
    parser = MagicMock()
    parser.parse.return_value = [signal]
    orch = _orchestrator(session_factory, broker, parser, hook)
    orch.ingestion_service.poll = AsyncMock(return_value=[tweet])

    assert await orch._process_iteration() is True
    assert broker.buys == 0
    assert [name for name, _details in hook.events] == ["uncertain_tweet"]
    parse = hook.events[0][1]["bot_parse"]
    assert parse["action"] == "BUY"
    assert parse["tickers"] == ["XYZ"]
    assert parse["rejection_reason"] == "trade_header_low_conf"
    with session_factory() as db:
        stored = db.execute(select(ParsedSignal).where(ParsedSignal.source_tweet_id == "hold-1")).scalar_one()
        assert stored.needs_review is True
        assert stored.review_reason == "trade_header_low_conf"
        assert stored.rejection_reason == HELD_FOR_SUPERVISOR
        assert stored.action == SignalAction.BUY
        assert list(db.execute(select(Trade)).scalars()) == []
        row = db.execute(select(Tweet).where(Tweet.tweet_id == "hold-1")).scalar_one()
        assert row.uncertain is True


async def test_high_confidence_trade_header_still_trades(session_factory) -> None:
    broker = _CountingBroker()
    hook = _RecordingHook()
    tweet = _seed_tweet(session_factory, "hold-2", "Trade\nAdding $XYZ 2% port")
    signal = TradeSignal(
        source_tweet_id="hold-2",
        ticker="XYZ",
        action=SignalAction.BUY,
        confidence=0.92,
        raw_text=tweet.text,
        needs_review=False,
        portfolio_allocation_pct=2,
    )
    parser = MagicMock()
    parser.parse.return_value = [signal]
    orch = _orchestrator(session_factory, broker, parser, hook)
    orch.ingestion_service.poll = AsyncMock(return_value=[tweet])

    assert await orch._process_iteration() is True
    assert broker.buys == 1
    assert hook.events == []
    with session_factory() as db:
        trades = list(db.execute(select(Trade)).scalars())
        assert len(trades) == 1
        assert trades[0].ticker == "XYZ"
        assert trades[0].source == "parser"
