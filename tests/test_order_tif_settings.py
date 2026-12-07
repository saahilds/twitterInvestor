from __future__ import annotations

import logging
from datetime import datetime
from zoneinfo import ZoneInfo

from app.config.settings import Settings
from app.execution.robinhood_broker import RobinhoodBroker
from app.models.db_models import SignalAction
from app.models.schemas import TradeSignal
from app.risk.risk_manager import RiskManager
from app.testing.risk_config import make_risk_config


def test_broker_defaults_to_gtc_and_respects_extended_hours_setting(monkeypatch) -> None:
    from app.risk.market_hours import TradingSession

    settings = Settings(order_time_in_force="gtc", order_extended_hours=True)
    broker = RobinhoodBroker(settings=settings, logger=logging.getLogger("test"))
    assert broker._time_in_force() == "gtc"
    monkeypatch.setattr(
        "app.execution.robinhood_broker.trading_session",
        lambda moment=None: TradingSession.EXTENDED,
    )
    assert broker._extended_hours() is True
    settings_off = Settings(order_extended_hours=False)
    broker_off = RobinhoodBroker(settings=settings_off, logger=logging.getLogger("test"))
    assert broker_off._extended_hours() is False


def test_fractional_quantity_forces_gfd_tif() -> None:
    settings = Settings(order_time_in_force="gtc", order_extended_hours=True)
    broker = RobinhoodBroker(settings=settings, logger=logging.getLogger("test"))
    assert broker._time_in_force(quantity=1.124031) == "gfd"
    assert broker._time_in_force(quantity=3.0) == "gtc"
    assert broker._time_in_force(quantity=0.5) == "gfd"


def test_extended_hours_false_during_regular_session(monkeypatch) -> None:
    from app.risk.market_hours import TradingSession

    settings = Settings(order_extended_hours=True)
    broker = RobinhoodBroker(settings=settings, logger=logging.getLogger("test"))
    monkeypatch.setattr(
        "app.execution.robinhood_broker.trading_session",
        lambda moment=None: TradingSession.REGULAR,
    )
    assert broker._extended_hours() is False
    assert broker._session_order_flags() == ("regular_hours", False)


def test_extended_hours_true_outside_regular_when_enabled(monkeypatch) -> None:
    from app.risk.market_hours import TradingSession

    settings = Settings(order_extended_hours=True)
    broker = RobinhoodBroker(settings=settings, logger=logging.getLogger("test"))
    monkeypatch.setattr(
        "app.execution.robinhood_broker.trading_session",
        lambda moment=None: TradingSession.ALL_DAY,
    )
    assert broker._extended_hours() is True
    assert broker._session_order_flags() == ("all_day_hours", True)


def test_submit_sell_order_passes_extended_hours(monkeypatch) -> None:
    """Non-regular sells must set matching extendedHours + market_hours."""
    from types import SimpleNamespace

    from app.risk.market_hours import TradingSession

    settings = Settings(order_extended_hours=True)
    broker = RobinhoodBroker(settings=settings, logger=logging.getLogger("test"))
    monkeypatch.setattr(
        "app.execution.robinhood_broker.trading_session",
        lambda moment=None: TradingSession.EXTENDED,
    )
    captured: dict = {}

    def fake_sell(**kwargs):
        captured.update(kwargs)
        return {"id": "sell-1"}

    monkeypatch.setattr(
        "app.execution.robinhood_broker.rh",
        SimpleNamespace(orders=SimpleNamespace(order_sell_fractional_by_quantity=fake_sell)),
    )
    broker._account_number = "acct"
    result = broker._submit_sell_order("NFLX", 1.5)
    assert result == {"id": "sell-1"}
    assert captured.get("extendedHours") is True
    assert captured.get("market_hours") == "extended_hours"
    assert captured.get("symbol") == "NFLX"
    assert captured.get("quantity") == 1.0  # whole shares outside regular


def test_risk_allows_outside_rth_when_extended_hours_enabled(db_session) -> None:
    manager = RiskManager(
        make_risk_config(trading_window_enabled=True, order_extended_hours=True)
    )
    # Sunday evening ET — outside regular hours.
    sunday = datetime(2026, 11, 29, 20, 0, tzinfo=ZoneInfo("America/New_York"))
    signal = TradeSignal(
        action=SignalAction.BUY,
        ticker="GOOGL",
        confidence=1.0,
        raw_text="Opened a 4% position in $GOOGL",
        source_tweet_id="tif-1",
        portfolio_allocation_pct=4.0,
    )
    result = manager.evaluate(
        signal,
        db_session,
        manager_id="individual",
        cash_available_usd=10_000.0,
        portfolio_value_usd=10_000.0,
        as_of=sunday,
    )
    assert result.allowed is True
    assert result.reason != "outside_market_hours"


def test_risk_blocks_outside_rth_when_extended_hours_off(db_session) -> None:
    manager = RiskManager(
        make_risk_config(trading_window_enabled=True, order_extended_hours=False)
    )
    sunday = datetime(2026, 11, 29, 20, 0, tzinfo=ZoneInfo("America/New_York"))
    signal = TradeSignal(
        action=SignalAction.BUY,
        ticker="GOOGL",
        confidence=1.0,
        raw_text="Opened a 4% position in $GOOGL",
        source_tweet_id="tif-2",
        portfolio_allocation_pct=4.0,
    )
    result = manager.evaluate(
        signal,
        db_session,
        manager_id="individual",
        cash_available_usd=10_000.0,
        portfolio_value_usd=10_000.0,
        as_of=sunday,
    )
    assert result.allowed is False
    assert result.reason == "outside_market_hours"
