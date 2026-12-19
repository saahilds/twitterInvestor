from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.db_models import ParsedSignal, SignalAction, Trade, Tweet
from app.parsing.stated_fill import extract_recap_entry_price, extract_stated_fill_price
from app.portfolio.ledger import trade_effective_quantity, trade_unit_price
from app.risk.market_hours import chart_session_bounds_utc
from app.services.trade_query import (
    DEFAULT_TRADE_SORT,
    fetch_dashboard_trades,
    normalize_trade_action_filter,
    normalize_trade_sort,
)
from app.services.tweet_query import normalize_ticker_prefix, resolve_tweet_window

FILL_QUALITY_MANAGER_ID = "individual"
_FILLED = "filled"


@dataclass(slots=True)
class SellBasis:
    avg_cost: float | None
    shares_held: float
    sell_qty: float
    realized_pnl: float | None
    realized_pnl_pct: float | None


@dataclass(slots=True)
class FillQualitySummary:
    fill_count: int
    priced_fill_count: int
    avg_gap_pct: float | None
    sell_count: int
    our_closed_count: int
    our_realized_pnl: float | None
    our_realized_pnl_pct: float | None
    our_avg_return_pct: float | None
    ck_closed_count: int
    ck_avg_return_pct: float | None
    pnl_mode: str = "realized"


@dataclass(slots=True)
class FillQualityRow:
    trade_id: int
    created_at: datetime
    ticker: str
    action: str
    quantity: float | None
    amount_usd: float
    our_fill_price: float | None
    ck_fill_price: float | None
    fill_gap: float | None
    fill_gap_pct: float | None
    avg_cost: float | None
    our_realized_pnl: float | None
    our_realized_pnl_pct: float | None
    ck_entry_price: float | None
    ck_return_pct: float | None
    source_tweet_id: str | None
    tweet_text: str | None


def fill_gap(our_fill: float | None, ck_fill: float | None) -> tuple[float | None, float | None]:
    if our_fill is None or ck_fill is None or ck_fill <= 0:
        return None, None
    gap = our_fill - ck_fill
    return gap, (gap / ck_fill) * 100.0


def _tweet_map(db: Session, tweet_ids: set[str]) -> dict[str, Tweet]:
    if not tweet_ids:
        return {}
    rows = db.execute(select(Tweet).where(Tweet.tweet_id.in_(tweet_ids))).scalars().all()
    return {row.tweet_id: row for row in rows}


def stated_fill_for_trade(trade: Trade, tweet: Tweet | None) -> float | None:
    text = None
    if tweet is not None:
        text = tweet.text
    elif trade.parsed_signal is not None:
        text = trade.parsed_signal.raw_text
    action = trade.action.value if hasattr(trade.action, "value") else str(trade.action)
    return extract_stated_fill_price(text, trade.ticker, action=action)


def sell_cost_snapshots(trades: list[Trade]) -> dict[int, SellBasis]:
    """Average-cost basis immediately before each filled sell, matching the bot ledger."""
    ordered = sorted(trades, key=lambda row: row.id)
    shares: dict[str, float] = {}
    cost: dict[str, float] = {}
    snapshots: dict[int, SellBasis] = {}

    for trade in ordered:
        if trade.status != _FILLED or trade.simulation:
            continue
        price = trade_unit_price(
            fill_price=trade.fill_price,
            limit_price=trade.limit_price,
            amount_usd=trade.amount_usd,
            quantity=trade.quantity,
        )
        qty = trade_effective_quantity(quantity=trade.quantity, amount_usd=trade.amount_usd, price=price)
        if price is None or qty is None or qty <= 0:
            continue
        ticker = trade.ticker.upper()
        held = shares.get(ticker, 0.0)
        basis = cost.get(ticker, 0.0)

        if trade.action == SignalAction.BUY:
            shares[ticker] = held + qty
            cost[ticker] = basis + qty * price
            continue
        if trade.action != SignalAction.SELL:
            continue

        avg_cost = (basis / held) if held > 0 else None
        sell_qty = min(qty, held) if held > 0 else 0.0
        realized = None
        realized_pct = None
        if avg_cost is not None and avg_cost > 0 and sell_qty > 0 and trade.fill_price:
            realized = (trade.fill_price - avg_cost) * sell_qty
            realized_pct = ((trade.fill_price / avg_cost) - 1.0) * 100.0
        snapshots[trade.id] = SellBasis(
            avg_cost=avg_cost,
            shares_held=held,
            sell_qty=sell_qty,
            realized_pnl=realized,
            realized_pnl_pct=realized_pct,
        )
        if sell_qty > 0 and avg_cost is not None:
            shares[ticker] = held - sell_qty
            cost[ticker] = basis - avg_cost * sell_qty

    return snapshots


def _prior_ck_buy_prices(
    db: Session,
    *,
    ticker: str,
    before: datetime,
) -> list[float]:
    rows = db.execute(
        select(ParsedSignal, Tweet)
        .join(Tweet, Tweet.id == ParsedSignal.tweet_pk)
        .where(ParsedSignal.manager_id == FILL_QUALITY_MANAGER_ID)
        .where(ParsedSignal.ticker == ticker.upper())
        .where(ParsedSignal.action == SignalAction.BUY)
        .where(Tweet.posted_at < before)
        .order_by(Tweet.posted_at.asc(), ParsedSignal.id.asc())
    ).all()
    prices: list[float] = []
    seen: set[str] = set()
    for signal, tweet in rows:
        if tweet.tweet_id in seen:
            continue
        seen.add(tweet.tweet_id)
        price = extract_stated_fill_price(tweet.text, ticker, action="BUY")
        if price is not None:
            prices.append(price)
    return prices


def ck_entry_for_sell(
    db: Session,
    *,
    ticker: str,
    tweet: Tweet | None,
    sold_at: datetime,
) -> float | None:
    if tweet is not None:
        recap = extract_recap_entry_price(tweet.text, ticker)
        if recap is not None:
            return recap
        before = tweet.posted_at
    else:
        before = sold_at
    prices = _prior_ck_buy_prices(db, ticker=ticker, before=before)
    if not prices:
        return None
    return sum(prices) / len(prices)


def ck_return_pct(ck_exit: float | None, ck_entry: float | None) -> float | None:
    if ck_exit is None or ck_entry is None or ck_entry <= 0:
        return None
    return ((ck_exit / ck_entry) - 1.0) * 100.0


def _mean(values: list[float]) -> float | None:
    if not values:
        return None
    return sum(values) / len(values)


def _sell_cost_basis(row: FillQualityRow) -> float | None:
    if row.our_realized_pnl is None:
        return None
    if row.our_realized_pnl_pct not in (None, 0):
        return row.our_realized_pnl / (row.our_realized_pnl_pct / 100.0)
    if row.avg_cost is not None and row.quantity:
        return row.avg_cost * row.quantity
    return None


def summarize_fill_quality_rows(rows: list[FillQualityRow]) -> FillQualitySummary:
    """Totals for the current fill-quality filter.

    Our P&L is the sum of realized dollars on sells with a cost basis, and the
    matching cost-weighted return. CK's total is the equal-weight average of
    recoverable close returns, because his posted sizes are not our fills.
    """
    gap_pcts = [row.fill_gap_pct for row in rows if row.fill_gap_pct is not None]
    sells = [row for row in rows if row.action == "SELL"]
    our_pnls: list[float] = []
    our_returns: list[float] = []
    our_costs: list[float] = []
    ck_returns: list[float] = []
    for row in sells:
        if row.our_realized_pnl is not None:
            our_pnls.append(row.our_realized_pnl)
            basis = _sell_cost_basis(row)
            if basis is not None and basis > 0:
                our_costs.append(basis)
        if row.our_realized_pnl_pct is not None:
            our_returns.append(row.our_realized_pnl_pct)
        if row.ck_return_pct is not None:
            ck_returns.append(row.ck_return_pct)

    our_pnl = sum(our_pnls) if our_pnls else None
    our_cost = sum(our_costs) if our_costs else None
    our_pnl_pct = None
    if our_pnl is not None and our_cost:
        our_pnl_pct = (our_pnl / our_cost) * 100.0

    return FillQualitySummary(
        fill_count=len(rows),
        priced_fill_count=len(gap_pcts),
        avg_gap_pct=_mean(gap_pcts),
        sell_count=len(sells),
        our_closed_count=len(our_pnls),
        our_realized_pnl=our_pnl,
        our_realized_pnl_pct=our_pnl_pct,
        our_avg_return_pct=_mean(our_returns),
        ck_closed_count=len(ck_returns),
        ck_avg_return_pct=_mean(ck_returns),
        pnl_mode="realized" if our_pnls or ck_returns else "none",
    )


def _buy_quantity(row: FillQualityRow) -> float | None:
    if row.quantity is not None and row.quantity > 0:
        return row.quantity
    if row.our_fill_price and row.our_fill_price > 0 and row.amount_usd:
        return row.amount_usd / row.our_fill_price
    return None


def mark_open_fill_quality_rows(
    rows: list[FillQualityRow],
    prices: dict[str, float | None],
) -> FillQualitySummary:
    """When the filter has buys and no sells, mark those opens to the latest price."""
    summary = summarize_fill_quality_rows(rows)
    if summary.sell_count > 0:
        return summary

    our_pnls: list[float] = []
    our_costs: list[float] = []
    ck_returns: list[float] = []
    for row in rows:
        if row.action != "BUY":
            continue
        last = prices.get(row.ticker.upper())
        if last is None or last <= 0:
            continue
        qty = _buy_quantity(row)
        if row.our_fill_price and row.our_fill_price > 0 and qty:
            our_pnls.append((last - row.our_fill_price) * qty)
            our_costs.append(row.our_fill_price * qty)
        if row.ck_fill_price and row.ck_fill_price > 0:
            ck_returns.append(((last / row.ck_fill_price) - 1.0) * 100.0)

    our_pnl = sum(our_pnls) if our_pnls else None
    our_cost = sum(our_costs) if our_costs else None
    our_pnl_pct = (our_pnl / our_cost) * 100.0 if our_pnl is not None and our_cost else None
    mode = "marked" if our_pnls or ck_returns else "none"
    return FillQualitySummary(
        fill_count=summary.fill_count,
        priced_fill_count=summary.priced_fill_count,
        avg_gap_pct=summary.avg_gap_pct,
        sell_count=summary.sell_count,
        our_closed_count=len(our_pnls),
        our_realized_pnl=our_pnl,
        our_realized_pnl_pct=our_pnl_pct,
        our_avg_return_pct=_mean(
            [
                ((prices[row.ticker.upper()] / row.our_fill_price) - 1.0) * 100.0
                for row in rows
                if row.action == "BUY"
                and row.our_fill_price
                and prices.get(row.ticker.upper())
            ]
        ),
        ck_closed_count=len(ck_returns),
        ck_avg_return_pct=_mean(ck_returns),
        pnl_mode=mode,
    )


def resolve_fill_quality_window(
    *,
    range_key: str,
    since: datetime | None,
    until: datetime | None,
    now: datetime | None = None,
) -> tuple[datetime | None, datetime]:
    """Trading-day 1d uses the 7:00 AM–8:00 PM ET session, else the shared tweet window."""
    if since is None and until is None and range_key == "1d":
        return chart_session_bounds_utc(now)
    return resolve_tweet_window(range_key=range_key, since=since, until=until, now=now)


def build_fill_quality_rows(
    db: Session,
    *,
    since: datetime | None,
    until: datetime,
    limit: int,
    ticker: str | None = None,
    action_filter: str = "all",
    sort: str = DEFAULT_TRADE_SORT,
) -> list[FillQualityRow]:
    history = list(
        db.execute(
            select(Trade)
            .where(Trade.manager_id == FILL_QUALITY_MANAGER_ID)
            .where(Trade.status == _FILLED)
            .where(Trade.simulation.is_(False))
            .order_by(Trade.id.asc())
        ).scalars().all()
    )
    snapshots = sell_cost_snapshots(history)

    visible = fetch_dashboard_trades(
        db,
        manager_id=FILL_QUALITY_MANAGER_ID,
        since=since,
        until=until,
        limit=limit,
        ticker=normalize_ticker_prefix(ticker),
        action_filter=normalize_trade_action_filter(action_filter),
        status_filter="filled",
        mode_filter="live",
        sort=normalize_trade_sort(sort),
    )
    tweets = _tweet_map(
        db,
        {row.source_tweet_id for row in visible if row.source_tweet_id},
    )

    rows: list[FillQualityRow] = []
    for trade in visible:
        tweet = tweets.get(trade.source_tweet_id or "")
        ck_fill = stated_fill_for_trade(trade, tweet)
        gap, gap_pct = fill_gap(trade.fill_price, ck_fill)
        avg_cost = None
        our_pnl = None
        our_pnl_pct = None
        ck_entry = None
        ck_ret = None
        if trade.action == SignalAction.SELL:
            basis = snapshots.get(trade.id)
            if basis is not None:
                avg_cost = basis.avg_cost
                our_pnl = basis.realized_pnl
                our_pnl_pct = basis.realized_pnl_pct
            ck_entry = ck_entry_for_sell(
                db,
                ticker=trade.ticker,
                tweet=tweet,
                sold_at=trade.created_at,
            )
            ck_ret = ck_return_pct(ck_fill, ck_entry)
        rows.append(
            FillQualityRow(
                trade_id=trade.id,
                created_at=trade.created_at,
                ticker=trade.ticker,
                action=trade.action.value,
                quantity=trade.quantity,
                amount_usd=trade.amount_usd,
                our_fill_price=trade.fill_price,
                ck_fill_price=ck_fill,
                fill_gap=gap,
                fill_gap_pct=gap_pct,
                avg_cost=avg_cost,
                our_realized_pnl=our_pnl,
                our_realized_pnl_pct=our_pnl_pct,
                ck_entry_price=ck_entry,
                ck_return_pct=ck_ret,
                source_tweet_id=trade.source_tweet_id,
                tweet_text=tweet.text if tweet is not None else None,
            )
        )
    return rows


def enrich_trade_reads(db: Session, trades: list[Trade]) -> list[dict]:
    tweets = _tweet_map(db, {row.source_tweet_id for row in trades if row.source_tweet_id})
    payload: list[dict] = []
    for trade in trades:
        item = {
            "id": trade.id,
            "parsed_signal_id": trade.parsed_signal_id,
            "source_tweet_id": trade.source_tweet_id,
            "ticker": trade.ticker,
            "action": trade.action,
            "amount_usd": trade.amount_usd,
            "quantity": trade.quantity,
            "status": trade.status,
            "simulation": trade.simulation,
            "broker_order_id": trade.broker_order_id,
            "order_type": trade.order_type,
            "ask_price": trade.ask_price,
            "limit_price": trade.limit_price,
            "fill_price": trade.fill_price,
            "error_message": trade.error_message,
            "account_number": trade.account_number,
            "manager_id": trade.manager_id,
            "source": trade.source,
            "rationale": trade.rationale,
            "created_at": trade.created_at,
            "updated_at": trade.updated_at,
        }
        tweet = tweets.get(trade.source_tweet_id or "")
        ck_fill = stated_fill_for_trade(trade, tweet)
        gap, gap_pct = fill_gap(trade.fill_price, ck_fill)
        item["ck_fill_price"] = ck_fill
        item["fill_gap"] = gap
        item["fill_gap_pct"] = gap_pct
        payload.append(item)
    return payload
