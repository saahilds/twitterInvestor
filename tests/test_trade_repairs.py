"""Regressions from the live Dell DB: exits, inverse ETFs, bare tickers, whole shares."""

from __future__ import annotations

import logging
from types import SimpleNamespace

import pytest

from app.execution.robinhood_broker import RobinhoodBroker
from app.execution.whole_share import (
    WHOLE_SHARE_QTY_ZERO,
    is_fractional_rejection,
    whole_share_quantity,
    whole_shares_to_sell,
)
from app.models.db_models import SignalAction
from app.models.schemas import TradeSignal
from app.parsing.hybrid_signal_parser import HybridSignalParser
from app.parsing.option_guard import is_option_like_ticker
from app.risk.market_hours import TradingSession
from app.risk.risk_manager import RiskManager
from app.services.uncertain_tweets import holds_for_supervisor
from app.testing.risk_config import make_risk_config
from app.config.settings import Settings

EXIT_TEXT = (
    "Trade\n\nHey guys,\n\nExited \n$IONZ\n for a very tiny gain at $16.85\n"
    "Exited \n$RGTZ\n for a 2% loss at $$13.94\n\n"
    "If the rumors from my thesis were true..."
)

ENTRY_TEXT = (
    "Trade\n\nHey guys,\n\n2% position in \n$RGTZ\n at $14.30.\n"
    "1% position in \n$IONZ\n $16.81\n\n2x short positions on these.\n\n"
    "I think quantum might be done for here..."
)

FRACTIONAL_DETAIL = "You cannot open new fractional positions on this stock."


def _parser() -> HybridSignalParser:
    return HybridSignalParser(known_tickers=["AAPL"])


def test_exit_tweet_sells_each_cashtag_in_full() -> None:
    by_ticker = {
        signal.ticker: signal
        for signal in _parser().parse(EXIT_TEXT, source_tweet_id="exit-1")
        if signal.action != SignalAction.IGNORE
    }
    assert set(by_ticker) == {"IONZ", "RGTZ"}
    assert by_ticker["IONZ"].action == SignalAction.SELL
    assert by_ticker["RGTZ"].action == SignalAction.SELL
    assert by_ticker["IONZ"].sell_fraction == 1.0
    assert by_ticker["RGTZ"].sell_fraction == 1.0
    assert by_ticker["RGTZ"].action != SignalAction.BUY


def test_entry_tweet_buys_inverse_etfs_at_stated_percents() -> None:
    by_ticker = {
        signal.ticker: signal
        for signal in _parser().parse(ENTRY_TEXT, source_tweet_id="entry-1")
        if signal.action != SignalAction.IGNORE
    }
    assert set(by_ticker) == {"RGTZ", "IONZ"}
    assert by_ticker["RGTZ"].action == SignalAction.BUY
    assert by_ticker["IONZ"].action == SignalAction.BUY
    assert by_ticker["RGTZ"].portfolio_allocation_pct == 2.0
    assert by_ticker["IONZ"].portfolio_allocation_pct == 1.0
    assert by_ticker["RGTZ"].needs_review is False
    assert by_ticker["RGTZ"].confidence >= 0.5
    assert by_ticker["IONZ"].confidence >= 0.5


def test_two_x_short_phrase_does_not_block_the_buy() -> None:
    signals = _parser().parse(ENTRY_TEXT, source_tweet_id="entry-2")
    assert all(signal.action != SignalAction.SELL for signal in signals)


def test_inverse_etfs_pass_equity_risk_checks(db_session) -> None:
    manager = RiskManager(make_risk_config())
    for ticker in ("RGTZ", "IONZ"):
        assert not is_option_like_ticker(ticker)
        signal = TradeSignal(
            source_tweet_id=f"etf-{ticker}",
            ticker=ticker,
            action=SignalAction.BUY,
            confidence=0.9,
            raw_text=f"2% position in ${ticker}",
            portfolio_allocation_pct=2,
        )
        result = manager.evaluate(
            signal,
            db_session,
            manager_id="individual",
            cash_available_usd=10_000,
            portfolio_value_usd=10_000,
        )
        assert result.allowed, result.reason
        assert result.normalized_trade_usd == 200.0
        assert result.normalized_trade_usd <= 10_000


def test_trade_header_bare_ticker_is_held_for_supervisor() -> None:
    signals = [
        signal
        for signal in _parser().parse("🚨Trade🚨 Buying RGTZ", source_tweet_id="bare-1")
        if signal.ticker == "RGTZ"
    ]
    assert len(signals) == 1
    signal = signals[0]
    assert signal.action == SignalAction.BUY
    assert signal.review_reason == "trade_header_bare_ticker"
    assert holds_for_supervisor(signal)


def test_non_header_unknown_bare_ticker_stays_ignored() -> None:
    signals = _parser().parse("Buying RGTZ here", source_tweet_id="bare-2")
    assert all(signal.ticker != "RGTZ" or signal.action == SignalAction.IGNORE for signal in signals)
    assert not any(holds_for_supervisor(signal) for signal in signals)


def test_fractional_rejection_matcher_and_floor() -> None:
    assert is_fractional_rejection(FRACTIONAL_DETAIL)
    assert is_fractional_rejection("This stock is not eligible for fractional trading.")
    assert not is_fractional_rejection("Extended hours and market hours mismatch.")
    assert whole_share_quantity(100, 33.4) == 2
    assert whole_share_quantity(40, 50) == 0
    assert whole_shares_to_sell(1.8, held=1.8) == 1
    assert whole_shares_to_sell(5, held=3.2) == 3


def _broker(monkeypatch, session: TradingSession) -> RobinhoodBroker:
    monkeypatch.setattr(
        "app.execution.robinhood_broker.trading_session",
        lambda moment=None: session,
    )
    return RobinhoodBroker(
        settings=Settings(
            simulation_mode=False,
            enable_live_trading=True,
            order_extended_hours=True,
        ),
        logger=logging.getLogger("test"),
    )


def test_fractional_rejection_retries_one_whole_share_limit(monkeypatch) -> None:
    calls: list[dict] = []

    def fake_order(**kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            return {"detail": FRACTIONAL_DETAIL}
        return {"id": "whole-1"}

    monkeypatch.setattr(
        "app.execution.robinhood_broker.rh",
        SimpleNamespace(
            stocks=SimpleNamespace(
                round_price=lambda price: round(float(price), 2),
                get_stock_quote_by_symbol=lambda symbol: {"ask_price": "16.81"},
                get_instruments_by_symbols=lambda symbol: [{"fractional_tradability": "tradable"}],
            ),
            orders=SimpleNamespace(order=fake_order),
        ),
    )
    broker = _broker(monkeypatch, TradingSession.REGULAR)
    broker._account_number = "acct"
    payload = broker._submit_limit_buy_at_ask("IONZ", 50)
    assert len(calls) == 2
    assert calls[0]["quantity"] != int(calls[0]["quantity"])
    assert calls[1]["quantity"] == 2
    assert calls[1]["limitPrice"] == pytest.approx(16.81)
    assert calls[1]["extendedHours"] is False
    assert calls[1]["market_hours"] == "regular_hours"
    assert calls[1]["quantity"] * calls[1]["limitPrice"] <= 50
    assert payload["order_id"] == "whole-1"
    assert payload["quantity"] == 2


def test_whole_share_qty_zero_skips_when_price_exceeds_cash(monkeypatch) -> None:
    monkeypatch.setattr(
        "app.execution.robinhood_broker.rh",
        SimpleNamespace(
            stocks=SimpleNamespace(
                round_price=lambda price: round(float(price), 2),
                get_stock_quote_by_symbol=lambda symbol: {"ask_price": "80"},
                get_instruments_by_symbols=lambda symbol: [
                    {"fractional_tradability": "untradable"}
                ],
            ),
            orders=SimpleNamespace(order=lambda **kwargs: {"id": "should-not"}),
        ),
    )
    broker = _broker(monkeypatch, TradingSession.REGULAR)
    broker._account_number = "acct"
    with pytest.raises(ValueError, match=WHOLE_SHARE_QTY_ZERO):
        broker._submit_limit_buy_at_ask("KRKNF", 40)


def test_fractional_sell_rejection_floors_without_exceeding_held(monkeypatch) -> None:
    calls: list[float] = []

    def fake_sell(**kwargs):
        calls.append(kwargs["quantity"])
        if len(calls) == 1:
            return {"detail": FRACTIONAL_DETAIL}
        return {"id": "sell-whole"}

    monkeypatch.setattr(
        "app.execution.robinhood_broker.rh",
        SimpleNamespace(
            stocks=SimpleNamespace(
                get_instruments_by_symbols=lambda symbol: [{"fractional_tradability": "tradable"}],
            ),
            orders=SimpleNamespace(order_sell_fractional_by_quantity=fake_sell),
        ),
    )
    broker = _broker(monkeypatch, TradingSession.REGULAR)
    broker._account_number = "acct"
    result = broker._submit_sell_order("RGTZ", 2.4)
    assert calls == [2.4, 2.0]
    assert result["id"] == "sell-whole"


def test_regular_hours_limit_buy_does_not_set_extended_hours(monkeypatch) -> None:
    """VICR $72.50 on 2026-12-03 17:54 UTC (12:54 ET) was rejected because
    extendedHours=true was paired with market_hours=regular_hours.
    """
    captured: dict = {}

    def fake_order(**kwargs):
        captured.update(kwargs)
        return {"id": "vicr-1"}

    monkeypatch.setattr(
        "app.execution.robinhood_broker.rh",
        SimpleNamespace(
            stocks=SimpleNamespace(
                round_price=lambda price: round(float(price), 2),
                get_stock_quote_by_symbol=lambda symbol: {"ask_price": "72.50"},
                get_instruments_by_symbols=lambda symbol: [{"fractional_tradability": "tradable"}],
            ),
            orders=SimpleNamespace(order=fake_order),
        ),
    )
    # 2026-12-03 17:54 UTC is 12:54 PM ET, inside regular hours.
    from datetime import datetime, timezone

    moment = datetime(2026, 12, 3, 17, 54, tzinfo=timezone.utc)
    assert TradingSession.REGULAR == __import__(
        "app.risk.market_hours", fromlist=["trading_session"]
    ).trading_session(moment)

    broker = _broker(monkeypatch, TradingSession.REGULAR)
    broker._account_number = "acct"
    broker._submit_limit_buy_at_ask("VICR", 72.50)
    assert captured["extendedHours"] is False
    assert captured["market_hours"] == "regular_hours"
    assert captured["symbol"] == "VICR"
