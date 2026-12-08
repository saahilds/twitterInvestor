from __future__ import annotations

import hashlib
import hmac
import importlib.util
import json
import logging
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.api.routes import create_router
from app.config.account_managers import AccountManagerConfig
from app.config.settings import Settings
from app.execution.mock_broker import MockBroker
from app.execution.robinhood_broker import RobinhoodBroker
from app.models.db_models import ParsedSignal, SignalAction, Trade, Tweet
from app.parsing.option_guard import is_option_like_ticker
from app.risk.risk_manager import RiskManager
from app.services.account_manager import AccountManager
from app.services.uncertain_tweets import HELD_FOR_SUPERVISOR
from app.testing.risk_config import make_risk_config

SECRET = "test-secret"


class CountingBroker(MockBroker):
    def __init__(self) -> None:
        self.buys = 0
        self.sells = 0

    async def buy_limit_at_ask(self, ticker: str, amount_usd: float):
        self.buys += 1
        return await super().buy_limit_at_ask(ticker, amount_usd)

    async def sell_market(self, ticker: str, quantity: float, *, amount_usd: float | None = None):
        self.sells += 1
        return await super().sell_market(ticker, quantity, amount_usd=amount_usd)


class FakeOrchestrator:
    def __init__(self, manager: AccountManager) -> None:
        self._paused = False
        self.managers = [manager]
        self._manager = manager

    def get_manager(self, manager_id: str):
        if manager_id == self._manager.id:
            return self._manager
        return None


def _settings(**overrides) -> Settings:
    values = dict(
        external_decisions_enabled=True,
        external_decision_secret=SECRET,
        simulation_mode=True,
        enable_live_trading=False,
        trading_window_enabled=False,
        broker_backend="mock",
        defer_outside_market_hours=True,
        external_decision_rate_limit_per_minute=30,
        external_decision_max_age_minutes=15,
        external_decision_max_trades=3,
    )
    values.update(overrides)
    return Settings(**values)


def _manager(session_factory, settings: Settings | None = None) -> tuple[AccountManager, CountingBroker]:
    settings = settings or _settings()
    broker = CountingBroker()
    manager = AccountManager(
        config=AccountManagerConfig(id="individual", robinhood_account="individual"),
        settings=settings,
        broker=broker,
        risk_manager=RiskManager(
            make_risk_config(trading_window_enabled=False, cooldown_seconds=300)
        ),
        session_factory=session_factory,
        logger=logging.getLogger("test"),
    )
    return manager, broker


def _client(session_factory, manager: AccountManager, settings: Settings | None = None) -> TestClient:
    settings = settings or manager.settings
    app = FastAPI()
    app.include_router(
        create_router(
            session_factory=session_factory,
            orchestrator=FakeOrchestrator(manager),
            settings=settings,
            manager_configs=[manager.config],
            trade_status_by_manager={},
        )
    )
    return TestClient(app)


def _sign(payload: dict, *, secret: str = SECRET, timestamp: int | None = None) -> tuple[bytes, dict[str, str]]:
    body = json.dumps(payload, separators=(",", ":")).encode()
    ts = str(int(time.time()) if timestamp is None else timestamp)
    digest = hmac.new(secret.encode(), ts.encode() + b"." + body, hashlib.sha256).hexdigest()
    headers = {
        "Content-Type": "application/json",
        "X-Timestamp": ts,
        "X-Signature": f"sha256={digest}",
    }
    return body, headers


def _post(client: TestClient, payload: dict, **sign_kwargs):
    body, headers = _sign(payload, **sign_kwargs)
    return client.post("/external/decision", content=body, headers=headers)


def _add_tweet(session_factory, tweet_id: str = "tw-1", *, uncertain: bool = True, minutes_ago: int = 1) -> None:
    with session_factory() as db:
        db.add(
            Tweet(
                tweet_id=tweet_id,
                account="CKCapitalxx",
                text="maybe adding $NVDA here",
                posted_at=datetime.now(timezone.utc) - timedelta(minutes=minutes_ago),
                uncertain=uncertain,
                url=f"https://x.com/CKCapitalxx/status/{tweet_id}",
            )
        )
        db.commit()


def _buy(tweet_id: str = "tw-1", **extra) -> dict:
    trade = {"ticker": "NVDA", "action": "BUY", "allocation_pct": 2}
    trade.update(extra)
    return {
        "tweet_id": tweet_id,
        "trades": [trade],
        "confidence": 0.8,
        "rationale": "Supervisor add.",
    }


def test_signature_good_bad_and_stale(session_factory) -> None:
    manager, broker = _manager(session_factory)
    client = _client(session_factory, manager)
    _add_tweet(session_factory)
    ok = _post(client, _buy())
    assert ok.status_code == 200, ok.text
    body = ok.json()
    assert body["trades"][0]["accepted"] is True
    assert body["trades"][0]["order_id"]
    assert broker.buys == 1

    bad_body, headers = _sign(_buy())
    headers["X-Signature"] = "sha256=" + "ab" * 32
    bad = client.post("/external/decision", content=bad_body, headers=headers)
    assert bad.status_code == 401
    assert bad.json()["detail"] == "bad_signature"

    short = client.post(
        "/external/decision",
        content=bad_body,
        headers={**headers, "X-Signature": "sha256=abcd"},
    )
    assert short.status_code == 401

    missing = client.post("/external/decision", content=bad_body, headers={"Content-Type": "application/json"})
    assert missing.status_code == 401
    assert missing.json()["detail"] == "missing_auth"

    stale = _post(client, _buy("tw-stale"), timestamp=int(time.time()) - 600)
    assert stale.status_code == 401
    assert stale.json()["detail"] == "stale_timestamp"


def test_disabled_without_flag_or_secret_is_404(session_factory) -> None:
    manager, _broker = _manager(session_factory, _settings(external_decisions_enabled=False))
    client = _client(session_factory, manager, manager.settings)
    response = _post(client, _buy())
    assert response.status_code == 404

    manager_b, _broker_b = _manager(session_factory, _settings(external_decision_secret=None))
    client_b = _client(session_factory, manager_b, manager_b.settings)
    assert _post(client_b, _buy()).status_code == 404


def test_idempotent_second_call_places_nothing(session_factory) -> None:
    manager, broker = _manager(session_factory)
    client = _client(session_factory, manager)
    _add_tweet(session_factory, "tw-idem")
    first = _post(client, _buy("tw-idem")).json()
    second_body = _buy("tw-idem")
    second_body["rationale"] = "A different story that must not trade."
    second_body["trades"] = [{"ticker": "AAPL", "action": "BUY", "allocation_pct": 5}]
    second = _post(client, second_body)
    assert second.status_code == 200
    assert second.json() == first
    assert broker.buys == 1
    with session_factory() as db:
        trades = list(db.execute(select(Trade)).scalars().all())
        assert len(trades) == 1
        assert trades[0].source == "grokbot"
        assert trades[0].rationale == "Supervisor add."


def test_max_age_and_non_uncertain_rejected(session_factory) -> None:
    manager, broker = _manager(session_factory)
    client = _client(session_factory, manager)
    _add_tweet(session_factory, "tw-old", minutes_ago=40)
    _add_tweet(session_factory, "tw-sure", uncertain=False)
    old = _post(client, _buy("tw-old"))
    assert old.status_code == 422
    assert old.json()["detail"] == "tweet_too_old"
    plain = _post(client, _buy("tw-sure"))
    assert plain.status_code == 422
    assert plain.json()["detail"] == "not_uncertain"
    missing = _post(client, _buy("missing"))
    assert missing.status_code == 404
    assert broker.buys == 0


def test_risk_checks_still_applied(session_factory) -> None:
    manager, broker = _manager(session_factory)
    client = _client(session_factory, manager)
    now = datetime.now(timezone.utc)
    with session_factory() as db:
        prior = Tweet(
            tweet_id="prior",
            account="CKCapitalxx",
            text="earlier",
            posted_at=now - timedelta(hours=2),
            uncertain=False,
        )
        db.add(prior)
        db.flush()
        signal = ParsedSignal(
            tweet_pk=prior.id,
            source_tweet_id="prior",
            ticker="NVDA",
            action=SignalAction.BUY,
            raw_text="earlier buy",
            manager_id="individual",
        )
        db.add(signal)
        db.flush()
        db.add(
            Trade(
                parsed_signal_id=signal.id,
                source_tweet_id="prior",
                ticker="NVDA",
                action=SignalAction.BUY,
                amount_usd=25,
                status="simulated",
                simulation=True,
                manager_id="individual",
                created_at=now,
            )
        )
        db.commit()
    _add_tweet(session_factory, "tw-cool")
    cooled = _post(client, _buy("tw-cool"))
    assert cooled.status_code == 200
    assert cooled.json()["trades"][0]["accepted"] is False
    assert cooled.json()["trades"][0]["reason"].startswith("cooldown_active")
    assert broker.buys == 0

    _add_tweet(session_factory, "tw-sell")
    sold = _post(
        client,
        {
            "tweet_id": "tw-sell",
            "trades": [{"ticker": "AAPL", "action": "SELL", "sell_fraction": 0.5}],
            "confidence": 0.7,
            "rationale": "Trim, but we do not hold it.",
        },
    )
    assert sold.json()["trades"][0]["accepted"] is False
    assert sold.json()["trades"][0]["reason"] == "short_not_allowed"
    assert broker.sells == 0


def test_hard_rules_options_complexity_and_shorts(session_factory) -> None:
    manager, broker = _manager(session_factory)
    client = _client(session_factory, manager)
    _add_tweet(session_factory, "tw-opt")
    _add_tweet(session_factory, "tw-occ")
    _add_tweet(session_factory, "tw-many")
    _add_tweet(session_factory, "tw-both")
    _add_tweet(session_factory, "tw-short")

    opted = _post(
        client,
        {
            "tweet_id": "tw-opt",
            "trades": [{"ticker": "NVDA", "action": "BUY", "allocation_pct": 1}],
            "confidence": 0.9,
            "rationale": "Buy the call.",
            "strike": 150,
            "expiry": "2026-12-18",
        },
    )
    assert opted.json()["reason"] == "options_not_supported"
    assert broker.buys == 0
    # Locked: a later equity-only body does not place.
    retry = _post(client, _buy("tw-opt"))
    assert retry.json()["reason"] == "options_not_supported"
    assert broker.buys == 0

    occ = _post(
        client,
        {
            "tweet_id": "tw-occ",
            "trades": [{"ticker": "AAPL250117C00150000", "action": "BUY"}],
            "confidence": 0.5,
            "rationale": "OCC symbol.",
        },
    )
    assert occ.json()["reason"] == "options_not_supported"

    many = _post(
        client,
        {
            "tweet_id": "tw-many",
            "trades": [
                {"ticker": "NVDA", "action": "BUY", "allocation_pct": 1},
                {"ticker": "AAPL", "action": "BUY", "allocation_pct": 1},
                {"ticker": "MSFT", "action": "BUY", "allocation_pct": 1},
                {"ticker": "AMZN", "action": "BUY", "allocation_pct": 1},
            ],
            "confidence": 0.6,
            "rationale": "Basket.",
        },
    )
    assert many.json()["reason"] == "needs_human"
    assert all(row["reason"] == "needs_human" for row in many.json()["trades"])

    both = _post(
        client,
        {
            "tweet_id": "tw-both",
            "trades": [{"ticker": "NVDA", "action": "BUY", "allocation_pct": 1, "sell_fraction": 0.5}],
            "confidence": 0.6,
            "rationale": "Two sizes.",
        },
    )
    assert both.json()["reason"] == "needs_human"

    short = _post(
        client,
        {
            "tweet_id": "tw-short",
            "trades": [{"ticker": "NVDA", "action": "SELL", "sell_fraction": 1.5}],
            "confidence": 0.6,
            "rationale": "Larger than the position.",
        },
    )
    assert short.json()["trades"][0]["reason"] == "short_not_allowed"
    assert short.json()["trades"][0]["accepted"] is False
    assert broker.buys == 0
    assert broker.sells == 0


def test_paused_rejects_without_locking(session_factory) -> None:
    manager, broker = _manager(session_factory)
    settings = manager.settings
    orch = FakeOrchestrator(manager)
    orch._paused = True
    app = FastAPI()
    app.include_router(
        create_router(
            session_factory=session_factory,
            orchestrator=orch,
            settings=settings,
            manager_configs=[manager.config],
            trade_status_by_manager={},
        )
    )
    client = TestClient(app)
    _add_tweet(session_factory, "tw-pause")
    paused = _post(client, _buy("tw-pause"))
    assert paused.json()["reason"] == "bot_paused"
    assert broker.buys == 0
    orch._paused = False
    placed = _post(client, _buy("tw-pause"))
    assert placed.json()["trades"][0]["accepted"] is True
    assert broker.buys == 1


def test_rate_limit(session_factory) -> None:
    manager, _broker = _manager(session_factory, _settings(external_decision_rate_limit_per_minute=2))
    client = _client(session_factory, manager, manager.settings)
    first = _post(client, _buy("a"))
    second = _post(client, _buy("b"))
    third = _post(client, _buy("c"))
    assert first.status_code != 429
    assert second.status_code != 429
    assert third.status_code == 429


def _load_proxy():
    path = Path(__file__).resolve().parents[1] / "scripts" / "runner" / "external_decision_proxy.py"
    spec = importlib.util.spec_from_file_location("external_decision_proxy", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_supervisor_can_confirm_a_held_trade_header(session_factory) -> None:
    manager, broker = _manager(session_factory)
    client = _client(session_factory, manager)
    now = datetime.now(timezone.utc)
    with session_factory() as db:
        tweet = Tweet(
            tweet_id="tw-held",
            account="CKCapitalxx",
            text="Trade\n$NVDA maybe",
            posted_at=now,
            uncertain=True,
        )
        db.add(tweet)
        db.flush()
        db.add(
            ParsedSignal(
                tweet_pk=tweet.id,
                source_tweet_id="tw-held",
                ticker="NVDA",
                action=SignalAction.BUY,
                confidence=0.41,
                raw_text=tweet.text,
                needs_review=True,
                review_reason="trade_header_low_conf",
                rejection_reason=HELD_FOR_SUPERVISOR,
                manager_id="individual",
            )
        )
        db.commit()
    placed = _post(client, _buy("tw-held"))
    assert placed.status_code == 200, placed.text
    assert placed.json()["trades"][0]["accepted"] is True
    assert broker.buys == 1


def test_option_ticker_and_proxy_path() -> None:
    proxy = _load_proxy()
    assert is_option_like_ticker("AAPL250117C00150000")
    assert is_option_like_ticker("NVDA1")
    assert not is_option_like_ticker("NVDA")
    assert proxy.is_proxied_request("POST", "/external/decision")
    assert not proxy.is_proxied_request("GET", "/external/decision")
    assert not proxy.is_proxied_request("POST", "/health")
    assert not proxy.is_proxied_request("POST", "/external/decision/extra")


def test_proxy_drains_body_before_keepalive_next_request() -> None:
    import http.client
    import socket
    import threading

    proxy = _load_proxy()
    server = proxy.ThreadingHTTPServer(("127.0.0.1", 0), proxy.DecisionProxyHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request("POST", "/", body=b"{}", headers={"Content-Type": "application/json"})
        first = conn.getresponse()
        assert first.status == 404
        assert first.read() == b"not_found"
        conn.request(
            "POST",
            "/external/decision",
            body=b'{"tweet_id":"1"}',
            headers={"Content-Type": "application/json"},
        )
        second = conn.getresponse()
        second_body = second.read()
        assert second.status != 501
        assert b"Unsupported method" not in second_body
        assert second.status == 502

        sock = socket.create_connection(("127.0.0.1", port), timeout=5)
        try:
            sock.sendall(
                b"POST / HTTP/1.1\r\nHost: localhost\r\nContent-Length: 70000\r\n\r\n"
            )
            data = b""
            while b"\r\n\r\n" not in data:
                chunk = sock.recv(4096)
                assert chunk, "proxy blocked instead of rejecting the oversized body"
                data += chunk
        finally:
            sock.close()
        head = data.split(b"\r\n", 1)[0]
        assert b"413" in head
        assert b"Connection: close" in data
    finally:
        server.shutdown()
        server.server_close()


def test_broker_refuses_option_symbol_before_any_order() -> None:
    broker = RobinhoodBroker(
        settings=Settings(simulation_mode=True, enable_live_trading=False, broker_backend="mock"),
        logger=logging.getLogger("test"),
    )
    import asyncio

    market = asyncio.run(broker.buy_market("AAPL250117C00150000", 25))
    assert market.status == "failed"
    assert market.error_message == "options_not_supported"
    # Live path is limit_at_ask — guard must hit before simulation/broker submit.
    limit = asyncio.run(broker.buy_limit_at_ask("AAPL250117C00150000", 25))
    assert limit.status == "failed"
    assert limit.error_message == "options_not_supported"


def test_replay_recovers_existing_grokbot_fill(session_factory) -> None:
    """If a place landed before the decision row was stored, retry must not reject."""
    manager, broker = _manager(session_factory)
    client = _client(session_factory, manager)
    _add_tweet(session_factory, "tw-replay")
    now = datetime.now(timezone.utc)
    with session_factory() as db:
        tweet = db.execute(select(Tweet).where(Tweet.tweet_id == "tw-replay")).scalar_one()
        signal = ParsedSignal(
            tweet_pk=tweet.id,
            source_tweet_id="tw-replay",
            ticker="NVDA",
            action=SignalAction.BUY,
            raw_text="maybe adding $NVDA here",
            manager_id="individual",
            source="grokbot",
            rationale="Prior fill.",
        )
        db.add(signal)
        db.flush()
        db.add(
            Trade(
                parsed_signal_id=signal.id,
                source_tweet_id="tw-replay",
                ticker="NVDA",
                action=SignalAction.BUY,
                amount_usd=25,
                status="simulated",
                simulation=True,
                manager_id="individual",
                source="grokbot",
                rationale="Prior fill.",
                broker_order_id="sim-prior",
                created_at=now,
            )
        )
        db.commit()

    response = _post(client, _buy("tw-replay"))
    assert response.status_code == 200
    body = response.json()
    assert body["trades"][0]["accepted"] is True
    assert body["trades"][0]["order_id"] == "sim-prior"
    assert broker.buys == 0
    # Locked for later calls.
    again = _post(client, _buy("tw-replay"))
    assert again.json() == body
