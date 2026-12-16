import pytest

from app.execution.holdings import BrokerHolding, position_quantity
from app.models.db_models import ParsedSignal, SignalAction, Trade
from app.models.schemas import TradeSignal
from app.parsing.hybrid_signal_parser import HybridSignalParser
from app.parsing.short_intent import is_short_open, is_short_open_for_ticker
from app.risk.risk_manager import RiskManager
from app.testing.risk_config import make_risk_config

MONDAY_SHORT = """🚨Trade🚨

Hey guys,

Decided to take a few shorts here.

Shorted $PANW with 1% port at $433.97.
Shorted $CRWD with 1% port at $229.02
"""

SHARED_SHORT = "🚨Trade🚨 Shorted $PANW and $CRWD with 1% port at $229.02."

COMMENTARY = """This isn't a call that these are bad companies.

$CRWD $PANW $NET $ZS $FTNT are some of the highest quality businesses in tech.

But quality and price are two different things.

CK Capital
@CKCapitalxx
26m
🚨Trade🚨
Shorted $PANW with 1% port at $433.97.
Shorted $CRWD with 1% port at $229.02
"""

POISON = """🚨Trade🚨

Shorted $PANW with 1% port at $433.97.

Also watching $NET $ZS here after the move.
"""

SHORT_RUN = (
    "This market only cares about momentum. "
    "Fundamentals matter over time, but in the short run money chases whatever is moving."
)

INVERSE = "🚨Trade🚨 Adding a 2x short position in $RGTZ with 2% port at $14.30."
COVER = "🚨Trade🚨 Covered the $CRWD short."
NON_HEADER_SHORT = "Shorted $CRWD with 1% port at $229.02."
SLEEVE = 5_000.0


def _by_ticker(signals):
    return {signal.ticker: signal for signal in signals}


def test_monday_short_alert_is_two_sleeve_shorts() -> None:
    parser = HybridSignalParser(known_tickers=["PANW", "CRWD"])
    found = _by_ticker(parser.parse(MONDAY_SHORT, source_tweet_id="short-1"))
    assert set(found) == {"PANW", "CRWD"}
    assert found["PANW"].action == SignalAction.SELL
    assert found["PANW"].open_short
    assert not found["PANW"].cover_short
    assert found["PANW"].portfolio_allocation_pct == 1.0
    assert found["PANW"].entry_price == 433.97
    assert found["CRWD"].open_short
    assert found["CRWD"].portfolio_allocation_pct == 1.0
    assert found["CRWD"].entry_price == 229.02


def test_quoted_short_does_not_short_the_commentary_names() -> None:
    parser = HybridSignalParser(known_tickers=["CRWD", "PANW", "NET", "ZS", "FTNT"])
    signals = parser.parse(COMMENTARY, source_tweet_id="quote-1")
    assert signals
    assert all(not signal.open_short for signal in signals)


def test_later_tickers_do_not_inherit_a_prior_short_line() -> None:
    parser = HybridSignalParser(known_tickers=["PANW", "NET", "ZS"])
    found = _by_ticker(parser.parse(POISON, source_tweet_id="poison-1"))
    assert found["PANW"].open_short
    assert found["PANW"].entry_price == 433.97
    assert not found["NET"].open_short
    assert not found["NET"].cover_short
    assert found["NET"].entry_price != 433.97
    assert not found["ZS"].open_short
    assert not found["ZS"].cover_short


def test_shared_short_verb_covers_both_cashtags() -> None:
    parser = HybridSignalParser(known_tickers=["PANW", "CRWD"])
    found = _by_ticker(parser.parse(SHARED_SHORT, source_tweet_id="shared-1"))
    assert found["PANW"].open_short
    assert found["CRWD"].open_short
    assert found["CRWD"].entry_price == 229.02


def test_non_header_short_is_ignored() -> None:
    parser = HybridSignalParser(known_tickers=["CRWD"])
    signal = parser.parse(NON_HEADER_SHORT, source_tweet_id="no-header")[0]
    assert signal.action == SignalAction.IGNORE
    assert not signal.open_short
    assert is_short_open_for_ticker(NON_HEADER_SHORT, "CRWD")


def test_short_run_and_inverse_etf_are_not_short_sales() -> None:
    assert not is_short_open("in the short run money chases whatever is moving")
    assert not is_short_open(INVERSE)
    parser = HybridSignalParser(known_tickers=["RGTZ"])
    signal = parser.parse(INVERSE, source_tweet_id="rgtz")[0]
    assert signal.action == SignalAction.BUY
    assert not signal.open_short
    parser = HybridSignalParser(known_tickers=[])
    assert parser.parse(SHORT_RUN, source_tweet_id="run")[0].action == SignalAction.IGNORE


def test_parenthetical_2x_short_underlying_is_not_a_short_sale() -> None:
    """Scraped inverse-ETF alerts put a newline between 'short' and the cashtag."""
    text = (
        "🚨Trade🚨\n\nHey guys,\n\nAdded 2% of the portfolio in \n$DAMD\n (2x short \n$AMD\n) "
        "at $9.42\nAdded 2% of the portfolio in \n$NVD\n (2x short \n$NVDA\n) at $7.30"
    )
    assert not is_short_open_for_ticker(text, "AMD")
    assert not is_short_open_for_ticker(text, "NVDA")
    parser = HybridSignalParser(known_tickers=["DAMD", "AMD", "NVD", "NVDA"])
    found = _by_ticker(parser.parse(text, source_tweet_id="damd-1"))
    assert found["DAMD"].action == SignalAction.BUY
    assert not found["DAMD"].open_short
    assert found["NVD"].action == SignalAction.BUY
    assert not found["NVD"].open_short
    assert not found["AMD"].open_short
    assert not found["NVDA"].open_short


def test_cover_buys_to_close() -> None:
    parser = HybridSignalParser(known_tickers=["CRWD"])
    signal = parser.parse(COVER, source_tweet_id="cover-1")[0]
    assert signal.ticker == "CRWD"
    assert signal.action == SignalAction.BUY
    assert signal.cover_short
    assert not signal.open_short


def test_short_is_one_percent_of_the_sleeve(db_session) -> None:
    manager = RiskManager(make_risk_config(live_trading_enabled=True))
    signal = TradeSignal(
        source_tweet_id="s-1",
        ticker="CRWD",
        action=SignalAction.SELL,
        raw_text="Shorted $CRWD with 1% port at $229.02",
        portfolio_allocation_pct=1.0,
        entry_price=229.02,
        open_short=True,
    )
    result = manager.evaluate(
        signal,
        db_session,
        manager_id="individual",
        cash_available_usd=1_000.0,
        portfolio_value_usd=SLEEVE,
        open_short_market_value_usd=0.0,
    )
    assert result.allowed
    assert result.reason == "short_open"
    assert result.normalized_trade_usd == 50.0
    assert result.sell_quantity == pytest.approx(50.0 / 229.02)


def test_short_refuses_an_existing_long(db_session) -> None:
    manager = RiskManager(make_risk_config(live_trading_enabled=True))
    signal = TradeSignal(
        source_tweet_id="s-long",
        ticker="CRWD",
        action=SignalAction.SELL,
        raw_text="Shorted $CRWD with 1% port at $229.02",
        portfolio_allocation_pct=1.0,
        entry_price=229.02,
        open_short=True,
    )
    holding = BrokerHolding(
        ticker="CRWD",
        quantity=2.0,
        average_cost=200.0,
        last_price=229.02,
        market_value=458.04,
        cost_basis=400.0,
        unrealized_pnl=58.04,
        unrealized_pnl_pct=14.51,
    )
    result = manager.evaluate(
        signal,
        db_session,
        manager_id="individual",
        cash_available_usd=1_000.0,
        portfolio_value_usd=SLEEVE,
        holding=holding,
        open_short_market_value_usd=0.0,
    )
    assert not result.allowed
    assert result.reason == "already_long:CRWD"


def test_short_book_cannot_exceed_cash(db_session) -> None:
    manager = RiskManager(make_risk_config(live_trading_enabled=True, cooldown_seconds=0))
    signal = TradeSignal(
        source_tweet_id="s-cap",
        ticker="PANW",
        action=SignalAction.SELL,
        raw_text="Shorted $PANW with 1% port at $433.97",
        portfolio_allocation_pct=1.0,
        entry_price=433.97,
        open_short=True,
    )
    result = manager.evaluate(
        signal,
        db_session,
        manager_id="individual",
        cash_available_usd=80.0,
        portfolio_value_usd=SLEEVE,
        open_short_market_value_usd=40.0,
    )
    assert not result.allowed
    assert result.reason == "short_exceeds_cash"


def test_pending_short_orders_count_toward_the_cash_cap(db_session) -> None:
    manager = RiskManager(make_risk_config(live_trading_enabled=True, cooldown_seconds=0))
    parsed = ParsedSignal(
        tweet_pk=1,
        source_tweet_id="s-first",
        ticker="CRWD",
        action=SignalAction.SELL,
        confidence=0.95,
        strength="strong",
        score=8,
        raw_text="Shorted $CRWD",
        manager_id="individual",
        suggested_trade_usd=50,
        open_short=True,
    )
    db_session.add(parsed)
    db_session.flush()
    db_session.add(
        Trade(
            parsed_signal_id=parsed.id,
            ticker="CRWD",
            action=SignalAction.SELL,
            amount_usd=50,
            quantity=0.2,
            status="submitted",
            simulation=False,
            broker_order_id="ord-1",
            response_json="{}",
            manager_id="individual",
        )
    )
    db_session.commit()
    signal = TradeSignal(
        source_tweet_id="s-second",
        ticker="PANW",
        action=SignalAction.SELL,
        raw_text="Shorted $PANW with 1% port at $433.97",
        portfolio_allocation_pct=1.0,
        entry_price=433.97,
        open_short=True,
    )
    result = manager.evaluate(
        signal,
        db_session,
        manager_id="individual",
        cash_available_usd=80.0,
        portfolio_value_usd=SLEEVE,
        open_short_market_value_usd=0.0,
    )
    assert not result.allowed
    assert result.reason == "short_exceeds_cash"


def test_cover_buys_only_the_open_short(db_session) -> None:
    manager = RiskManager(make_risk_config(live_trading_enabled=True))
    signal = TradeSignal(
        source_tweet_id="c-1",
        ticker="CRWD",
        action=SignalAction.BUY,
        raw_text="Covered the $CRWD short with 5% port",
        portfolio_allocation_pct=5.0,
        cover_short=True,
    )
    holding = BrokerHolding(
        ticker="CRWD",
        quantity=-0.2,
        average_cost=229.02,
        last_price=220.0,
        market_value=-44.0,
        cost_basis=-45.804,
        unrealized_pnl=1.804,
        unrealized_pnl_pct=None,
    )
    result = manager.evaluate(
        signal,
        db_session,
        manager_id="individual",
        cash_available_usd=1_000.0,
        portfolio_value_usd=SLEEVE,
        holding=holding,
    )
    assert result.allowed
    assert result.reason == "short_cover"
    assert result.sell_quantity == 0.2
    assert result.normalized_trade_usd == 44.0


def test_cover_refuses_when_cash_is_unknown(db_session) -> None:
    manager = RiskManager(make_risk_config(live_trading_enabled=True))
    signal = TradeSignal(
        source_tweet_id="c-cash",
        ticker="CRWD",
        action=SignalAction.BUY,
        raw_text="Covered the $CRWD short",
        cover_short=True,
    )
    holding = BrokerHolding(
        ticker="CRWD",
        quantity=-0.2,
        average_cost=229.02,
        last_price=220.0,
        market_value=-44.0,
        cost_basis=-45.804,
        unrealized_pnl=1.804,
        unrealized_pnl_pct=None,
    )
    result = manager.evaluate(
        signal,
        db_session,
        manager_id="individual",
        cash_available_usd=None,
        portfolio_value_usd=SLEEVE,
        holding=holding,
    )
    assert not result.allowed
    assert result.reason == "insufficient_cash_data"


def test_cover_without_a_short_is_refused(db_session) -> None:
    manager = RiskManager(make_risk_config())
    signal = TradeSignal(
        source_tweet_id="c-none",
        ticker="CRWD",
        action=SignalAction.BUY,
        raw_text="Covered the $CRWD short",
        cover_short=True,
    )
    result = manager.evaluate(
        signal,
        db_session,
        manager_id="individual",
        cash_available_usd=1_000.0,
        portfolio_value_usd=SLEEVE,
    )
    assert not result.allowed
    assert result.reason == "no_short_to_cover:CRWD"


def test_position_quantity_keeps_shorts() -> None:
    assert position_quantity({"quantity": "-1.5"}) == -1.5
    assert position_quantity({"quantity": "2", "type": "short"}) == -2
    assert position_quantity({"quantity": "0"}) is None
