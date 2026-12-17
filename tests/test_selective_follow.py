"""Unit tests for selective-follow gates and short round-up."""
from __future__ import annotations

from app.models.db_models import SignalAction
from app.models.schemas import TradeSignal
from app.risk.risk_manager import RiskManager
from app.risk.selective_follow import (
    SelectiveFollowConfig,
    evaluate_buy,
    evaluate_short_open,
    evaluate_signal,
    is_upsize_text,
)
from app.testing.risk_config import make_risk_config


CFG = SelectiveFollowConfig(enabled=True)


def test_is_upsize_text() -> None:
    assert is_upsize_text("Upsized $NFLX from 3% to 4% at $63")
    assert is_upsize_text("from 8% to 10% in $CRDO")
    assert not is_upsize_text("Added 2% in $PENG at $40")
    assert not is_upsize_text("Trimmed from 10% to 8%")


def test_skip_inverse_etf() -> None:
    decision = evaluate_buy(
        ticker="DAMD",
        raw_text="Added 2% in $DAMD at $9.42",
        alloc_pct=2.0,
        entry_price=9.42,
        config=CFG,
    )
    assert not decision.allowed
    assert decision.reason == "selective_inverse_etf"


def test_skip_deny_industry_nbis() -> None:
    decision = evaluate_buy(
        ticker="NBIS",
        raw_text="Added 3% in $NBIS at $100",
        alloc_pct=3.0,
        entry_price=100.0,
        config=CFG,
    )
    assert not decision.allowed
    assert decision.reason and "deny_industry" in decision.reason


def test_skip_upsize() -> None:
    decision = evaluate_buy(
        ticker="CRDO",
        raw_text="Upsized $CRDO from 8% to 10% at $120",
        alloc_pct=2.0,
        entry_price=120.0,
        config=CFG,
    )
    assert not decision.allowed
    assert decision.reason == "selective_skip_upsize"


def test_min_alloc_and_price_band() -> None:
    too_small = evaluate_buy(
        ticker="PENG",
        raw_text="Added 1% in $PENG at $40",
        alloc_pct=1.0,
        entry_price=40.0,
        config=CFG,
    )
    assert too_small.reason == "selective_alloc_too_small"

    too_high = evaluate_buy(
        ticker="PENG",
        raw_text="Added 3% in $PENG at $200",
        alloc_pct=3.0,
        entry_price=200.0,
        config=CFG,
    )
    assert too_high.reason == "selective_price_too_high"

    ok = evaluate_buy(
        ticker="PENG",
        raw_text="Added 3% in $PENG at $40",
        alloc_pct=3.0,
        entry_price=40.0,
        config=CFG,
    )
    assert ok.allowed


def test_sells_and_covers_pass() -> None:
    sell = evaluate_signal(
        action="SELL",
        ticker="NBIS",
        raw_text="Sold $NBIS at $90",
        alloc_pct=2.0,
        entry_price=90.0,
        config=CFG,
    )
    assert sell.allowed
    cover = evaluate_signal(
        action="BUY",
        ticker="CRWD",
        raw_text="Cover the $CRWD short at $282",
        alloc_pct=None,
        entry_price=282.0,
        cover_short=True,
        config=CFG,
    )
    assert cover.allowed


def test_short_round_up_crwd_ok_panw_blocked() -> None:
    crwd = evaluate_short_open(
        ticker="CRWD",
        raw_text="Shorted $CRWD with 1% port at $229.02",
        alloc_pct=1.0,
        entry_price=229.02,
        portfolio_usd=10_000.0,
        config=CFG,
    )
    assert crwd.allowed
    assert crwd.short_quantity == 1.0
    assert crwd.short_notional_usd == 229.02

    panw = evaluate_short_open(
        ticker="PANW",
        raw_text="Shorted $PANW with 1% port at $433.97",
        alloc_pct=1.0,
        entry_price=433.97,
        portfolio_usd=10_000.0,
        config=CFG,
    )
    assert not panw.allowed
    assert panw.reason in {
        "selective_short_price_too_high",
        "selective_short_round_up_too_costly",
    }


def test_risk_manager_applies_selective_follow(db_session) -> None:
    config = make_risk_config(
        selective_follow=SelectiveFollowConfig(enabled=True),
        live_trading_enabled=False,
    )
    manager = RiskManager(config)
    signal = TradeSignal(
        source_tweet_id="sel-damd",
        ticker="DAMD",
        action=SignalAction.BUY,
        raw_text="Trade\nAdded 2% of the portfolio in $DAMD at $9.42",
        portfolio_allocation_pct=2.0,
        entry_price=9.42,
    )
    result = manager.evaluate(
        signal,
        db_session,
        manager_id="individual",
        cash_available_usd=5_000.0,
        portfolio_value_usd=10_000.0,
    )
    assert not result.allowed
    assert result.reason == "selective_inverse_etf"


def test_risk_manager_short_round_up(db_session) -> None:
    config = make_risk_config(
        selective_follow=SelectiveFollowConfig(enabled=True),
        live_trading_enabled=False,
    )
    manager = RiskManager(config)
    signal = TradeSignal(
        source_tweet_id="sel-crwd",
        ticker="CRWD",
        action=SignalAction.SELL,
        raw_text="Trade\nShorted $CRWD with 1% port at $229.02",
        portfolio_allocation_pct=1.0,
        open_short=True,
        entry_price=229.02,
    )
    result = manager.evaluate(
        signal,
        db_session,
        manager_id="individual",
        cash_available_usd=5_000.0,
        portfolio_value_usd=10_000.0,
    )
    assert result.allowed
    assert result.sell_quantity == 1.0
    assert result.normalized_trade_usd == 229.02
