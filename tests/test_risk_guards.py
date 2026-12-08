from datetime import datetime, timezone

from app.execution.holdings import BrokerHolding
from app.models.db_models import ParsedSignal, SignalAction, Trade
from app.models.schemas import TradeSignal
from app.risk.risk_manager import RiskManager


from app.testing.risk_config import make_risk_config


def _manager(**overrides) -> RiskManager:
    return RiskManager(make_risk_config(**overrides))


def test_risk_rejects_sell_when_not_in_portfolio(db_session) -> None:
    manager = _manager(live_trading_enabled=True)
    signal = TradeSignal(
        source_tweet_id="t-sell",
        ticker="NVDA",
        action=SignalAction.SELL,
        raw_text="selling NVDA",
        sell_fraction=1.0,
    )
    result = manager.evaluate(signal, db_session, holding=None, manager_id="individual")
    assert not result.allowed
    assert result.reason == "not_in_portfolio:NVDA"


def test_risk_sells_fraction_of_portfolio_holding(db_session) -> None:
    manager = _manager(live_trading_enabled=True, max_sell_notional_pct=100.0)
    holding = BrokerHolding(
        ticker="ADEA",
        quantity=20.0,
        average_cost=10.0,
        last_price=50.0,
        market_value=1000.0,
        cost_basis=200.0,
        unrealized_pnl=800.0,
        unrealized_pnl_pct=400.0,
    )
    signal = TradeSignal(
        source_tweet_id="t-sell-half",
        ticker="ADEA",
        action=SignalAction.SELL,
        raw_text="sold half my $ADEA",
        sell_fraction=0.5,
    )
    result = manager.evaluate(
        signal,
        db_session,
        holding=holding,
        manager_id="individual",
        portfolio_value_usd=10_000.0,
    )
    assert result.allowed
    assert result.normalized_trade_usd == 500.0
    assert result.sell_fraction == 0.5
    assert result.sell_quantity == 10.0
    assert result.reason == "sell_50pct_portfolio"


def test_buy_is_capped_to_available_cash(db_session) -> None:
    """Requested notional may shrink to settled cash. It must not exceed it."""
    manager = _manager()
    signal = TradeSignal(
        source_tweet_id="cash-cap",
        ticker="NVDA",
        action=SignalAction.BUY,
        confidence=0.9,
        raw_text="buy $NVDA 50% port",
        portfolio_allocation_pct=50,
    )
    result = manager.evaluate(
        signal,
        db_session,
        manager_id="individual",
        cash_available_usd=40,
        portfolio_value_usd=10_000,
    )
    assert result.allowed
    assert result.normalized_trade_usd is not None
    assert result.normalized_trade_usd <= 40


def test_risk_rejects_option_like_ticker(db_session) -> None:
    manager = _manager()
    signal = TradeSignal(
        source_tweet_id="occ",
        ticker="AAPL250117C00150000",
        action=SignalAction.BUY,
        confidence=0.9,
        raw_text="buy the call",
    )
    result = manager.evaluate(signal, db_session, manager_id="individual", cash_available_usd=1_000)
    assert not result.allowed
    assert result.reason == "options_not_supported"


def test_sell_fraction_above_one_never_exceeds_position(db_session) -> None:
    manager = _manager(max_sell_notional_pct=100.0)
    holding = BrokerHolding(
        ticker="NVDA",
        quantity=10.0,
        average_cost=20.0,
        last_price=50.0,
        market_value=500.0,
        cost_basis=200.0,
        unrealized_pnl=300.0,
        unrealized_pnl_pct=150.0,
    )
    signal = TradeSignal(
        source_tweet_id="short",
        ticker="NVDA",
        action=SignalAction.SELL,
        raw_text="sell 200% of NVDA",
        sell_fraction=2.0,
    )
    result = manager.evaluate(
        signal,
        db_session,
        holding=holding,
        manager_id="individual",
        portfolio_value_usd=10_000.0,
    )
    assert result.allowed
    assert result.sell_quantity is not None
    assert result.sell_quantity <= holding.quantity


def test_risk_rejects_non_us_symbol(db_session) -> None:
    manager = _manager()
    signal = TradeSignal(
        source_tweet_id="t-ax",
        ticker="EOS.AX",
        action=SignalAction.BUY,
        raw_text="adding EOS.AX",
        suggested_trade_usd=1,
    )
    result = manager.evaluate(signal, db_session, manager_id="individual")
    assert not result.allowed
    assert result.reason.startswith("non_us_symbol")


def test_risk_rejects_duplicate_tweet(db_session) -> None:
    manager = _manager()
    parsed = ParsedSignal(
        tweet_pk=1,
        source_tweet_id="tweet-100",
        ticker="NVDA",
        action=SignalAction.BUY,
        confidence=0.8,
        strength="medium",
        score=3,
        raw_text="adding NVDA",
        manager_id="individual",
        suggested_trade_usd=1,
    )
    db_session.add(parsed)
    db_session.flush()
    db_session.add(
        Trade(
            parsed_signal_id=parsed.id,
            ticker="NVDA",
            action=SignalAction.BUY,
            amount_usd=1,
            quantity=0.01,
            status="simulated",
            simulation=True,
            broker_order_id="x",
            response_json="{}",
            manager_id="individual",
        )
    )
    db_session.commit()

    signal = TradeSignal(
        source_tweet_id="tweet-100",
        ticker="NVDA",
        action=SignalAction.BUY,
        raw_text="adding NVDA again",
        suggested_trade_usd=1,
    )
    result = manager.evaluate(signal, db_session, manager_id="individual")
    assert not result.allowed
    assert result.reason.startswith("duplicate_tweet")


def test_risk_daily_limit_per_ticker(db_session) -> None:
    manager = _manager(
        cooldown_seconds=0,
        duplicate_window_seconds=0,
        daily_limit_counts_simulation=True,
    )
    parsed = ParsedSignal(
        tweet_pk=1,
        source_tweet_id="tweet-1",
        ticker="NVDA",
        action=SignalAction.BUY,
        confidence=0.8,
        strength="medium",
        score=3,
        raw_text="adding NVDA",
        manager_id="individual",
        suggested_trade_usd=1,
    )
    db_session.add(parsed)
    db_session.flush()
    db_session.add(
        Trade(
            parsed_signal_id=parsed.id,
            ticker="NVDA",
            action=SignalAction.BUY,
            amount_usd=1,
            quantity=0.01,
            status="simulated",
            simulation=True,
            broker_order_id="x",
            response_json="{}",
            manager_id="individual",
            created_at=datetime.now(timezone.utc),
        )
    )
    db_session.commit()

    signal = TradeSignal(
        source_tweet_id="tweet-2",
        ticker="NVDA",
        action=SignalAction.BUY,
        raw_text="adding NVDA",
        suggested_trade_usd=1,
    )
    result = manager.evaluate(signal, db_session, manager_id="individual")
    assert not result.allowed
    assert result.reason.startswith("daily_limit")
