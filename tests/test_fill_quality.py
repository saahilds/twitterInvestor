from datetime import datetime, timedelta, timezone

from app.models.db_models import ParsedSignal, SignalAction, Trade, Tweet
from app.services.fill_quality import (
    FillQualityRow,
    build_fill_quality_rows,
    mark_open_fill_quality_rows,
    resolve_fill_quality_window,
    sell_cost_snapshots,
    summarize_fill_quality_rows,
)
from app.services.tweet_query import resolve_tweet_window


def _tweet(db, *, tweet_id: str, text: str, posted_at: datetime) -> Tweet:
    row = Tweet(
        tweet_id=tweet_id,
        account="CKCapitalxx",
        text=text,
        posted_at=posted_at,
        fetched_at=posted_at,
        is_reply=False,
        is_retweet=False,
    )
    db.add(row)
    db.flush()
    return row


def _signal(db, tweet: Tweet, *, ticker: str, action: SignalAction) -> ParsedSignal:
    row = ParsedSignal(
        tweet=tweet,
        source_tweet_id=tweet.tweet_id,
        ticker=ticker,
        action=action,
        confidence=0.9,
        strength="strong",
        score=5,
        raw_text=tweet.text,
        suggested_trade_usd=50.0,
        manager_id="individual",
        created_at=tweet.posted_at,
    )
    db.add(row)
    db.flush()
    return row


def _trade(
    db,
    signal: ParsedSignal,
    *,
    ticker: str,
    action: SignalAction,
    fill_price: float,
    quantity: float,
    created_at: datetime,
    manager_id: str = "individual",
) -> Trade:
    row = Trade(
        parsed_signal_id=signal.id,
        source_tweet_id=signal.source_tweet_id,
        ticker=ticker,
        action=action,
        amount_usd=fill_price * quantity,
        quantity=quantity,
        status="filled",
        simulation=False,
        fill_price=fill_price,
        manager_id=manager_id,
        created_at=created_at,
        updated_at=created_at,
    )
    db.add(row)
    db.flush()
    return row


def test_buy_row_compares_ck_and_our_fill(db_session) -> None:
    now = datetime(2026, 12, 16, 19, 35, tzinfo=timezone.utc)
    tweet = _tweet(
        db_session,
        tweet_id="buy1",
        text="Trade Upsized $RKLB from 5% to 6% at $52.42",
        posted_at=now,
    )
    signal = _signal(db_session, tweet, ticker="RKLB", action=SignalAction.BUY)
    _trade(
        db_session,
        signal,
        ticker="RKLB",
        action=SignalAction.BUY,
        fill_price=54.84,
        quantity=0.91,
        created_at=now,
    )
    db_session.commit()

    rows = build_fill_quality_rows(
        db_session,
        since=None,
        until=now + timedelta(hours=1),
        limit=50,
    )
    assert len(rows) == 1
    assert rows[0].ck_fill_price == 52.42
    assert rows[0].our_fill_price == 54.84
    assert rows[0].fill_gap == 54.84 - 52.42
    assert rows[0].our_realized_pnl is None


def test_sell_uses_average_cost_and_ck_recap(db_session) -> None:
    buy_at = datetime(2026, 12, 16, 19, 35, tzinfo=timezone.utc)
    sell_at = datetime(2026, 12, 18, 20, 30, tzinfo=timezone.utc)
    buy_tweet = _tweet(
        db_session,
        tweet_id="buy1",
        text="Trade Upsized $RKLB from 5% to 6% at $52.42",
        posted_at=buy_at,
    )
    sell_tweet = _tweet(
        db_session,
        tweet_id="sell1",
        text=(
            "Trade Trimmed $RKLB from 6% to 5% at $59.48. "
            "Selling the shares I bought 2 days ago at $52.42 for a 14% gain."
        ),
        posted_at=sell_at,
    )
    buy_signal = _signal(db_session, buy_tweet, ticker="RKLB", action=SignalAction.BUY)
    sell_signal = _signal(db_session, sell_tweet, ticker="RKLB", action=SignalAction.SELL)
    _trade(
        db_session,
        buy_signal,
        ticker="RKLB",
        action=SignalAction.BUY,
        fill_price=54.84,
        quantity=0.910913,
        created_at=buy_at,
    )
    sell = _trade(
        db_session,
        sell_signal,
        ticker="RKLB",
        action=SignalAction.SELL,
        fill_price=59.59,
        quantity=0.43455,
        created_at=sell_at,
    )
    db_session.commit()

    rows = build_fill_quality_rows(
        db_session,
        since=None,
        until=sell_at + timedelta(hours=1),
        limit=50,
        action_filter="sell",
    )
    assert len(rows) == 1
    row = rows[0]
    assert row.trade_id == sell.id
    assert row.ck_fill_price == 59.48
    assert row.our_fill_price == 59.59
    assert row.avg_cost == 54.84
    assert row.our_realized_pnl is not None
    assert abs(row.our_realized_pnl - ((59.59 - 54.84) * 0.43455)) < 1e-9
    assert row.ck_entry_price == 52.42
    assert row.ck_return_pct is not None
    assert abs(row.ck_return_pct - (((59.48 / 52.42) - 1.0) * 100.0)) < 1e-9


def test_sell_without_basis_keeps_blank_return(db_session) -> None:
    now = datetime(2026, 8, 31, 13, 51, tzinfo=timezone.utc)
    tweet = _tweet(
        db_session,
        tweet_id="asts",
        text="Trade Cutting $ASTS and $KRKNF here.",
        posted_at=now,
    )
    signal = _signal(db_session, tweet, ticker="ASTS", action=SignalAction.SELL)
    _trade(
        db_session,
        signal,
        ticker="ASTS",
        action=SignalAction.SELL,
        fill_price=57.185,
        quantity=1.0,
        created_at=now,
    )
    db_session.commit()

    rows = build_fill_quality_rows(
        db_session,
        since=None,
        until=now + timedelta(hours=1),
        limit=50,
    )
    assert len(rows) == 1
    assert rows[0].ck_fill_price is None
    assert rows[0].our_fill_price == 57.185
    assert rows[0].avg_cost is None
    assert rows[0].our_realized_pnl is None


def test_joint_fills_are_excluded(db_session) -> None:
    now = datetime(2026, 12, 17, 15, 5, tzinfo=timezone.utc)
    tweet = _tweet(
        db_session,
        tweet_id="laes",
        text="Trade 1% in $LAES at $3.03",
        posted_at=now,
    )
    signal = _signal(db_session, tweet, ticker="LAES", action=SignalAction.BUY)
    _trade(
        db_session,
        signal,
        ticker="LAES",
        action=SignalAction.BUY,
        fill_price=3.05,
        quantity=10,
        created_at=now,
        manager_id="joint",
    )
    db_session.commit()

    rows = build_fill_quality_rows(
        db_session,
        since=None,
        until=now + timedelta(hours=1),
        limit=50,
    )
    assert rows == []


def test_average_cost_snapshot_uses_prior_buys() -> None:
    buy = Trade(
        id=1,
        parsed_signal_id=1,
        ticker="NBIS",
        action=SignalAction.BUY,
        amount_usd=200,
        quantity=2,
        status="filled",
        simulation=False,
        fill_price=100,
        manager_id="individual",
    )
    add = Trade(
        id=2,
        parsed_signal_id=2,
        ticker="NBIS",
        action=SignalAction.BUY,
        amount_usd=120,
        quantity=1,
        status="filled",
        simulation=False,
        fill_price=120,
        manager_id="individual",
    )
    sell = Trade(
        id=3,
        parsed_signal_id=3,
        ticker="NBIS",
        action=SignalAction.SELL,
        amount_usd=110,
        quantity=1,
        status="filled",
        simulation=False,
        fill_price=110,
        manager_id="individual",
    )
    snapshots = sell_cost_snapshots([buy, add, sell])
    assert snapshots[3].avg_cost == (200 + 120) / 3


def _summary_row(**overrides) -> FillQualityRow:
    payload = dict(
        trade_id=1,
        created_at=datetime(2026, 12, 18, tzinfo=timezone.utc),
        ticker="RKLB",
        action="SELL",
        quantity=1.0,
        amount_usd=50.0,
        our_fill_price=110.0,
        ck_fill_price=100.0,
        fill_gap=10.0,
        fill_gap_pct=10.0,
        avg_cost=100.0,
        our_realized_pnl=10.0,
        our_realized_pnl_pct=10.0,
        ck_entry_price=80.0,
        ck_return_pct=25.0,
        source_tweet_id="t1",
        tweet_text=None,
    )
    payload.update(overrides)
    return FillQualityRow(**payload)


def test_summary_totals_our_pnl_and_ck_average_return() -> None:
    rows = [
        _summary_row(
            trade_id=1,
            action="BUY",
            fill_gap_pct=2.0,
            our_realized_pnl=None,
            our_realized_pnl_pct=None,
            ck_return_pct=None,
            avg_cost=None,
        ),
        _summary_row(trade_id=2, our_realized_pnl=10.0, our_realized_pnl_pct=10.0, ck_return_pct=20.0),
        _summary_row(
            trade_id=3,
            ticker="NBIS",
            quantity=2.0,
            avg_cost=50.0,
            our_realized_pnl=-20.0,
            our_realized_pnl_pct=-20.0,
            ck_return_pct=-10.0,
            fill_gap_pct=-1.0,
        ),
        _summary_row(
            trade_id=4,
            ticker="LITE",
            our_realized_pnl=None,
            our_realized_pnl_pct=None,
            avg_cost=None,
            ck_return_pct=None,
            fill_gap_pct=None,
            ck_fill_price=None,
        ),
    ]
    summary = summarize_fill_quality_rows(rows)
    assert summary.fill_count == 4
    assert summary.priced_fill_count == 3
    assert summary.avg_gap_pct == (2.0 + 10.0 - 1.0) / 3
    assert summary.sell_count == 3
    assert summary.our_closed_count == 2
    assert summary.our_realized_pnl == -10.0
    # $100 basis on the first close and $100 basis on the second.
    assert summary.our_realized_pnl_pct == -5.0
    assert summary.our_avg_return_pct == -5.0
    assert summary.ck_closed_count == 2
    assert summary.ck_avg_return_pct == 5.0
    assert summary.pnl_mode == "realized"


def test_trading_day_window_uses_last_session_on_weekend() -> None:
    saturday = datetime(2026, 12, 19, 17, 0, tzinfo=timezone.utc)  # 12:00 PM ET
    since, until = resolve_fill_quality_window(
        range_key="1d",
        since=None,
        until=None,
        now=saturday,
    )
    assert since == datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)  # Friday 7:00 AM ET
    assert until == datetime(2026, 12, 19, 1, 0, tzinfo=timezone.utc)  # Friday 8:00 PM ET


def test_week_window_stays_on_the_shared_rolling_range() -> None:
    saturday = datetime(2026, 12, 19, 17, 0, tzinfo=timezone.utc)
    fill_since, fill_until = resolve_fill_quality_window(
        range_key="1w",
        since=None,
        until=None,
        now=saturday,
    )
    tweet_since, tweet_until = resolve_tweet_window(
        range_key="1w",
        since=None,
        until=None,
        now=saturday,
    )
    assert (fill_since, fill_until) == (tweet_since, tweet_until)


def test_open_buys_mark_to_latest_when_nothing_sold() -> None:
    rows = [
        _summary_row(
            trade_id=1,
            action="BUY",
            ticker="PANW",
            quantity=0.1,
            amount_usd=49.317,
            our_fill_price=493.17,
            ck_fill_price=493.62,
            fill_gap_pct=-0.09,
            avg_cost=None,
            our_realized_pnl=None,
            our_realized_pnl_pct=None,
            ck_return_pct=None,
        )
    ]
    summary = mark_open_fill_quality_rows(rows, {"PANW": 500.0})
    assert summary.pnl_mode == "marked"
    assert summary.our_realized_pnl is not None
    assert abs(summary.our_realized_pnl - ((500.0 - 493.17) * 0.1)) < 1e-9
    assert summary.ck_avg_return_pct is not None
    assert abs(summary.ck_avg_return_pct - (((500.0 / 493.62) - 1.0) * 100.0)) < 1e-9


def test_mark_leaves_realized_totals_when_a_sell_is_present() -> None:
    rows = [
        _summary_row(trade_id=1, action="BUY", our_realized_pnl=None, our_realized_pnl_pct=None, ck_return_pct=None),
        _summary_row(trade_id=2, our_realized_pnl=10.0, our_realized_pnl_pct=10.0, ck_return_pct=5.0),
    ]
    summary = mark_open_fill_quality_rows(rows, {"RKLB": 200.0})
    assert summary.pnl_mode == "realized"
    assert summary.our_realized_pnl == 10.0
    assert summary.ck_avg_return_pct == 5.0
