from __future__ import annotations

import logging
import threading
import time

from app.ingestion.service import TweetIngestionService
from app.models.db_models import SignalAction
from app.models.schemas import TradeSignal
from app.parsing.hybrid_signal_parser import HybridSignalParser
from app.parsing.ml_action_classifier import ActionPrediction
from app.services.grokbot_webhook import GrokbotWebhook
from app.services.uncertain_tweets import is_uncertain_signal
from unittest.mock import MagicMock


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
