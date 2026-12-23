from __future__ import annotations

from datetime import datetime, timezone

from app.models.db_models import PortfolioSyncReport, SignalAction
from app.parsing.performance_recap import is_performance_recap
from app.parsing.portfolio_image import parse_portfolio_text
from app.parsing.tweet_text import order_block_reason, tweet_needs_full_text, tweet_text_is_truncated
from app.services.portfolio_sync import _allowed_media_url
from app.portfolio.ledger import TradeLot, build_portfolio_ledger
from app.risk.price_guard import buy_price_decision, sell_price_decision
from app.services.admin_hub import list_admin_actions
from app.services.portfolio_sync import SleeveLot, propose_sync_trades

RECAP = """
Despite the rocky conditions, it feels good to see how my recent trades have played out.

Recent buys:

$ADTN
 +18.4% (bought $5.80)

$SMTC
 +16.4% (added $101.20)

$MSFT
"""


def test_show_more_marks_a_post_truncated() -> None:
    assert tweet_text_is_truncated("Adding $NVDA here. Show more")
    assert not tweet_text_is_truncated("Adding $NVDA here at $120.")


def test_silent_cut_near_the_old_limit_needs_the_status_page() -> None:
    cut = (RECAP.strip() + "\n" + ("commentary " * 20)).strip()
    assert len(cut) >= 260
    assert tweet_needs_full_text(cut)
    assert not tweet_needs_full_text("Trade Bought $NVDA at $120.")


def test_recap_and_truncated_posts_are_blocked_from_orders() -> None:
    assert order_block_reason(RECAP) == "performance_recap"
    assert order_block_reason("Adding $NVDA. Show more") == "tweet_truncated"
    assert order_block_reason("Portfolio Update.") == "portfolio_update"
    assert order_block_reason("Trade Bought $ADTN at $5.80 with 2% of the portfolio.") is None


def test_performance_recap_is_detected_and_a_trade_alert_is_not() -> None:
    assert is_performance_recap(RECAP)
    assert is_performance_recap("Daily recap. Today was green.")
    assert not is_performance_recap("Trade Bought $ADTN at $5.80 with 2% of the portfolio.")


def test_submitted_and_unidentified_rows_are_not_shares() -> None:
    ledger = build_portfolio_ledger(
        [
            TradeLot(
                trade_id=1,
                ticker="SMTC",
                action=SignalAction.BUY,
                amount_usd=100.0,
                quantity=1.5,
                fill_price=100.0,
                limit_price=100.0,
                status="submitted",
                simulation=False,
                broker_order_id="ord-open",
            ),
            TradeLot(
                trade_id=2,
                ticker="SMTC",
                action=SignalAction.BUY,
                amount_usd=50.0,
                quantity=0.4,
                fill_price=100.0,
                limit_price=100.0,
                status="filled",
                simulation=False,
                broker_order_id=None,
            ),
            TradeLot(
                trade_id=3,
                ticker="SMTC",
                action=SignalAction.BUY,
                amount_usd=49.0,
                quantity=0.49,
                fill_price=100.0,
                limit_price=100.0,
                status="filled",
                simulation=False,
                broker_order_id="ord-fill",
            ),
        ]
    )
    assert ledger.positions["SMTC"].shares_held == 0.49


def test_buy_holds_when_ask_is_more_than_two_percent_above_stated() -> None:
    assert buy_price_decision(ask=102.0, stated_price=100.0).allowed
    blocked = buy_price_decision(ask=102.01, stated_price=100.0)
    assert not blocked.allowed
    assert blocked.reason == "buy_chase_above_stated"
    assert buy_price_decision(ask=150.0, stated_price=None).allowed


def test_sell_allows_a_small_drop_and_requires_profit_after_a_bad_drop() -> None:
    assert sell_price_decision(bid=97.0, stated_price=100.0, average_cost=110.0).allowed
    profitable = sell_price_decision(bid=96.0, stated_price=100.0, average_cost=90.0)
    assert profitable.allowed
    blocked = sell_price_decision(bid=96.0, stated_price=100.0, average_cost=99.0)
    assert not blocked.allowed
    assert blocked.reason == "sell_drop_not_profitable"
    assert sell_price_decision(bid=50.0, stated_price=None, average_cost=40.0).allowed


def test_portfolio_sync_lists_trades_and_does_not_treat_shorts_as_buys() -> None:
    parsed = parse_portfolio_text(
        """
        Portfolio Update
        SGOV 20.5%
        AMZN 8.0%
        META 6.0%
        GOOGL 6.0%
        NBIS 6.0%
        BE 6.0%
        RKLB 6.0%
        COHR 4.5%
        UBER 4.0%
        NFLX 4.0%
        PENG 4.0%
        VRT 4.0%
        SMTC 4.0%
        MSFT 3.0%
        SQQQ 2.0%
        AMAT 2.0%
        VICR 2.0%
        SILC 2.0%
        ADTN 2.0%
        PANW (S) 1.0%
        CRWD (S) 1.0%
        ORCL 1.0%
        LAES 1.0%
        """
    )
    assert parsed.complete
    trades = propose_sync_trades(
        parsed,
        [SleeveLot(ticker="META", shares=0.1, price=700.0)],
        sleeve_usd=5000.0,
    )
    actions = {(trade.ticker, trade.action) for trade in trades}
    assert ("META", "BUY") in actions
    assert ("PANW", "SHORT") in actions
    assert ("PANW", "BUY") not in actions

    missing_price = propose_sync_trades(
        parsed,
        [SleeveLot(ticker="META", shares=0.4, price=None)],
        sleeve_usd=5000.0,
    )
    meta = [trade for trade in missing_price if trade.ticker == "META"]
    assert meta and meta[0].action == "REVIEW"
    assert all(trade.action != "BUY" or trade.ticker != "META" for trade in missing_price)


def test_portfolio_images_download_only_from_x_media() -> None:
    assert _allowed_media_url("https://pbs.twimg.com/media/abc.jpg")
    assert not _allowed_media_url("https://example.com/media/abc.jpg")
    assert not _allowed_media_url("http://pbs.twimg.com/media/abc.jpg")


def test_admin_hub_lists_portfolio_sync_trades(db_session) -> None:
    db_session.add(
        PortfolioSyncReport(
            tweet_id="port-1",
            complete=True,
            trades_json='[{"ticker":"META","action":"BUY","detail":"BUY META"}]',
            detail="BUY META about $200 toward 6%",
            created_at=datetime.now(timezone.utc),
        )
    )
    db_session.commit()
    items = list_admin_actions(db_session)
    assert any(item.item_key == "portfolio_sync:port-1" for item in items)
