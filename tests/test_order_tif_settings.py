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


def test_broker_defaults_to_gtc_extended_hours() -> None:
    settings = Settings(order_time_in_force="gtc", order_extended_hours=True)
    broker = RobinhoodBroker(settings=settings, logger=logging.getLogger("test"))
    assert broker._time_in_force() == "gtc"
    assert broker._extended_hours() is True


def test_fractional_quantity_forces_gfd_tif() -> None:
    settings = Settings(order_time_in_force="gtc", order_extended_hours=True)
    broker = RobinhoodBroker(settings=settings, logger=logging.getLogger("test"))
    assert broker._time_in_force(quantity=1.124031) == "gfd"
    assert broker._time_in_force(quantity=3.0) == "gtc"
    assert broker._time_in_force(quantity=0.5) == "gfd"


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
