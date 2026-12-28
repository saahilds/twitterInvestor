"""Regression: selective policy beats full-mirror on closed-book fixtures.

Uses frozen closed round-trips from the merged CK DB backtest (slip applied).
Full live DB backtest: ``scripts/backtest_selective_follow.py``.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from app.risk.selective_follow import SelectiveFollowConfig, evaluate_signal

# Closed round-trips after 0.75% slip (from ck_selective_closed analysis).
# pnl_slip is the historical outcome; we check the policy would keep winners
# and drop the known loser patterns (upsizes, inverse ETFs, deny industries).
CLOSED_FIXTURES = [
    # winners we want to keep
    {
        "ticker": "PENG",
        "action": "BUY",
        "alloc": 3.0,
        "entry": 40.0,
        "raw": "Trade\nAdded 3% in $PENG at $40",
        "pnl_slip": 134.15,
        "expect_allow": True,
    },
    {
        "ticker": "SMTC",
        "action": "BUY",
        "alloc": 2.7,
        "entry": 80.0,
        "raw": "Trade\nAdded 2.7% in $SMTC at $80",
        "pnl_slip": 95.95,
        "expect_allow": True,
    },
    {
        "ticker": "VST",
        "action": "BUY",
        "alloc": 3.0,
        "entry": 136.44,
        "raw": "Trade\nAdded 3% in $VST at $136.44",
        "pnl_slip": 47.09,
        "expect_allow": True,
    },
    # losers we want to skip
    {
        "ticker": "NBIS",
        "action": "BUY",
        "alloc": 2.0,
        "entry": 200.0,
        "raw": "Trade\nUpsized $NBIS from 8% to 10% at $200",
        "pnl_slip": -64.94,
        "expect_allow": False,
    },
    {
        "ticker": "DAMD",
        "action": "BUY",
        "alloc": 2.0,
        "entry": 9.42,
        "raw": "Trade\nAdded 2% in $DAMD at $9.42",
        "pnl_slip": -4.95,
        "expect_allow": False,
    },
    {
        "ticker": "RGTZ",
        "action": "BUY",
        "alloc": 2.0,
        "entry": 14.30,
        "raw": "Trade\nAdded 2% in $RGTZ at $14.30",
        "pnl_slip": -7.94,
        "expect_allow": False,
    },
    {
        "ticker": "BE",
        "action": "BUY",
        "alloc": 2.0,
        "entry": 100.0,
        "raw": "Trade\nAdded 2% in $BE at $100",
        "pnl_slip": -10.92,
        "expect_allow": False,
    },
    {
        "ticker": "COHR",
        "action": "BUY",
        "alloc": 2.0,
        "entry": 80.0,
        "raw": "Trade\nAdded 2% in $COHR at $80",
        "pnl_slip": -11.23,
        "expect_allow": False,
    },
    {
        "ticker": "GOOGL",
        "action": "BUY",
        "alloc": 3.0,
        "entry": 140.0,
        "raw": "Trade\nAdded 3% in $GOOGL at $140",
        "pnl_slip": 0.0,
        "expect_allow": True,
    },
]


def test_closed_fixture_policy_filters_known_losers() -> None:
    config = SelectiveFollowConfig(enabled=True)
    kept_pnl = 0.0
    full_pnl = 0.0
    for row in CLOSED_FIXTURES:
        full_pnl += row["pnl_slip"]
        decision = evaluate_signal(
            action=row["action"],
            ticker=row["ticker"],
            raw_text=row["raw"],
            alloc_pct=row["alloc"],
            entry_price=row["entry"],
            portfolio_usd=10_000.0,
            config=config,
        )
        assert decision.allowed is row["expect_allow"], (
            f"{row['ticker']}: allowed={decision.allowed} reason={decision.reason}"
        )
        if decision.allowed:
            kept_pnl += row["pnl_slip"]
    assert kept_pnl > full_pnl
    assert kept_pnl > 0


@pytest.mark.integration
def test_full_db_backtest_selective_beats_mirror() -> None:
    import importlib.util
    import sys

    db = Path("trading_bot.db")
    if not db.exists():
        pytest.skip("trading_bot.db not present")
    path = Path(__file__).resolve().parents[1] / "scripts" / "backtest_selective_follow.py"
    spec = importlib.util.spec_from_file_location("backtest_selective_follow", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules["backtest_selective_follow"] = mod
    spec.loader.exec_module(mod)

    legs, n_trade = mod.load_legs(db)
    assert n_trade > 50
    assert len(legs) > 20
    full = mod.simulate(legs, selective=False)
    sel = mod.simulate(legs, selective=True)
    # Selective must cut gross exposure and improve vs full-mirror.
    assert sel["legs_kept"] < full["legs_kept"]
    assert sel["total_slip"] > full["total_slip"]
    assert sel["realized_slip"] >= full["realized_slip"] - 1.0
