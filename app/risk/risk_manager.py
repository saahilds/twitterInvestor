from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session

from app.execution.holdings import BrokerHolding
from app.models.db_models import ParsedSignal, SignalAction, Trade
from app.models.schemas import RiskCheckResult, TradeSignal
from app.parsing.buy_conviction import BuyConviction
from app.risk.market_hours import is_within_regular_market_hours, us_trading_day_start_utc
from app.risk.portfolio_sizing import (
    resolve_buy_allocation_pct,
    resolve_buy_notional_usd,
    resolve_max_sell_notional_usd,
    resolve_min_trade_notional_usd,
    resolve_portfolio_value,
)
from app.risk.sell_sizing import holding_market_value_usd, resolve_sell_order, sell_fraction_to_target_weight
from app.parsing.option_guard import is_option_like_ticker
from app.risk.selective_follow import SelectiveFollowConfig, evaluate_signal
from app.services.uncertain_tweets import HELD_FOR_SUPERVISOR

_NOT_A_PRIOR_ORDER = frozenset({HELD_FOR_SUPERVISOR, "swing_exit_unmatched"})
from app.services.recognized_tickers import RecognizedTickerRegistry
from app.services.watchlist import WatchlistRegistry


@dataclass(slots=True)
class RiskConfig:
    default_buy_allocation_pct: float
    standard_buy_allocation_pct_max: float
    reload_buy_allocation_pct_max: float
    thesis_buy_allocation_pct_min: float
    thesis_buy_allocation_pct_max: float
    min_trade_notional_pct: float
    min_trade_notional_usd: float
    cash_buffer_pct: float
    max_sell_notional_pct: float
    ck_portfolio_usd: float
    cooldown_seconds: int
    duplicate_window_seconds: int
    trading_window_enabled: bool = True
    # When True, allow placing GTC/extended-hours orders outside RTH.
    order_extended_hours: bool = True
    us_symbols_only: bool = True
    max_trades_per_ticker_per_day: int = 1
    daily_limit_counts_simulation: bool = False
    live_trading_enabled: bool = False
    min_sell_notional_usd: float = 1.0
    watchlist_stale_days: int = 30
    watchlist_max_conviction_score: float = 5.0
    selective_follow: SelectiveFollowConfig | None = None


_PENDING_SHORT_STATUSES = frozenset(
    {"submitted", "open", "queued", "pending", "partially_filled", "simulated"}
)
_LIVE_PENDING_SHORT_STATUSES = frozenset(
    {"submitted", "open", "queued", "pending", "partially_filled"}
)


class RiskManager:
    """Minimal risk checks for Phase 1 safety."""

    def __init__(
        self,
        config: RiskConfig,
        registry: RecognizedTickerRegistry | None = None,
        watchlist: WatchlistRegistry | None = None,
    ) -> None:
        self.config = config
        self.registry = registry or RecognizedTickerRegistry()
        self.watchlist = watchlist or WatchlistRegistry(
            max_conviction_score=config.watchlist_max_conviction_score,
            stale_days=config.watchlist_stale_days,
        )

    def evaluate(
        self,
        signal: TradeSignal,
        db: Session,
        *,
        manager_id: str,
        cash_available_usd: float | None = None,
        portfolio_value_usd: float | None = None,
        holding: BrokerHolding | None = None,
        as_of: datetime | None = None,
        admin_override: bool = False,
        exclude_parsed_signal_id: int | None = None,
        open_short_market_value_usd: float | None = None,
        short_book_known: bool = True,
    ) -> RiskCheckResult:
        if signal.action == SignalAction.IGNORE:
            return RiskCheckResult(allowed=False, reason="parser_action_ignore")

        if signal.action == SignalAction.WATCH:
            return RiskCheckResult(allowed=False, reason="watch_signal_no_trade")

        if not signal.ticker:
            return RiskCheckResult(allowed=False, reason="missing_ticker")

        ticker = signal.ticker.upper()
        if is_option_like_ticker(ticker):
            return RiskCheckResult(allowed=False, reason="options_not_supported")
        # Previously traded tickers (for sizing metadata / bare-ticker parse hints).
        recognized = self.registry.is_recognized(ticker, db, manager_id=manager_id)

        if self.config.us_symbols_only and not _is_us_symbol(ticker):
            return RiskCheckResult(allowed=False, reason=f"non_us_symbol:{ticker}")

        if (
            self.config.trading_window_enabled
            and not self.config.order_extended_hours
            and not is_within_regular_market_hours(as_of)
        ):
            return RiskCheckResult(allowed=False, reason="outside_market_hours")

        portfolio = resolve_portfolio_value(
            portfolio_value_usd=portfolio_value_usd,
            simulation_portfolio_usd=self.config.ck_portfolio_usd,
        )
        selective = self.config.selective_follow
        if selective is not None and selective.enabled:
            decision = evaluate_signal(
                action=signal.action.value,
                ticker=ticker,
                raw_text=signal.raw_text,
                alloc_pct=signal.portfolio_allocation_pct,
                entry_price=signal.entry_price,
                open_short=bool(signal.open_short),
                cover_short=bool(signal.cover_short),
                portfolio_usd=portfolio,
                config=selective,
            )
            if not decision.allowed:
                return RiskCheckResult(allowed=False, reason=decision.reason or "selective_follow")

        min_notional = resolve_min_trade_notional_usd(
            portfolio,
            min_trade_notional_pct=self.config.min_trade_notional_pct,
            min_trade_notional_usd=self.config.min_trade_notional_usd,
        )

        sell_fraction: float | None = None
        sell_quantity: float | None = None
        buy_conviction: BuyConviction | None = None
        short_size_reason: str | None = None
        if signal.open_short:
            sized = self._size_short_open(
                signal,
                ticker=ticker,
                portfolio=portfolio,
                holding=holding,
                min_notional=min_notional,
            )
            if isinstance(sized, RiskCheckResult):
                return sized
            normalized_trade, sell_quantity, short_size_reason = sized
            is_new_ticker = holding is None or holding.quantity >= 0
        elif signal.cover_short:
            if self.config.live_trading_enabled and cash_available_usd is None:
                return RiskCheckResult(allowed=False, reason="insufficient_cash_data")
            sized = self._size_short_cover(
                signal,
                ticker=ticker,
                portfolio=portfolio,
                holding=holding,
            )
            if isinstance(sized, RiskCheckResult):
                return sized
            normalized_trade, sell_quantity = sized
            is_new_ticker = False
        elif signal.action == SignalAction.SELL:
            if holding is None or holding.quantity <= 0:
                return RiskCheckResult(allowed=False, reason=f"not_in_portfolio:{ticker}")
            market_value = holding_market_value_usd(holding)
            if market_value is None or market_value <= 0:
                return RiskCheckResult(allowed=False, reason="invalid_sell_size")
            explicit_sell_sizing = (
                signal.target_portfolio_pct is not None or signal.sell_sizing_explicit
            )
            if signal.target_portfolio_pct is not None:
                computed = sell_fraction_to_target_weight(
                    holding_market_value=market_value,
                    portfolio_value_usd=portfolio,
                    target_portfolio_pct=signal.target_portfolio_pct,
                )
                if computed is None:
                    return RiskCheckResult(
                        allowed=False,
                        reason=f"already_at_or_below_target:{ticker}",
                    )
                sell_fraction = computed
            else:
                sell_fraction = signal.sell_fraction if signal.sell_fraction is not None else 1.0
            if not explicit_sell_sizing:
                sell_fraction = min(
                    1.0,
                    self._watchlist_multiplier(ticker, db, manager_id=manager_id) * sell_fraction,
                )
            if sell_fraction <= 0:
                return RiskCheckResult(allowed=False, reason="sell_fraction_zero")
            if explicit_sell_sizing:
                # Exact tweet sizing is authoritative, bounded only by shares owned.
                max_sell_notional = market_value
            else:
                max_sell_notional = max(
                    self.config.min_sell_notional_usd,
                    resolve_max_sell_notional_usd(portfolio, self.config.max_sell_notional_pct),
                )
            sell_order = resolve_sell_order(
                holding,
                sell_fraction,
                max_trade_size_usd=max_sell_notional,
                min_trade_notional_usd=self.config.min_sell_notional_usd,
            )
            if sell_order is None or sell_order.amount_usd <= 0:
                return RiskCheckResult(allowed=False, reason="invalid_sell_size")
            normalized_trade = sell_order.amount_usd
            sell_quantity = sell_order.quantity
            is_new_ticker = False
        else:
            if self.config.live_trading_enabled and cash_available_usd is None:
                return RiskCheckResult(allowed=False, reason="insufficient_cash_data")

            normalized_trade, is_new_ticker, buy_conviction = self._resolve_trade_size(
                signal=signal,
                recognized=recognized,
                portfolio_value_usd=portfolio,
                cash_available_usd=cash_available_usd,
                db=db,
                manager_id=manager_id,
            )
            if normalized_trade <= 0 or normalized_trade < min_notional:
                return RiskCheckResult(allowed=False, reason="insufficient_cash")

        # Buys are sized from settled cash (see buying_power.cash_available_from_account_profile).
        # Never let a notional through that is larger than that cash figure.
        if (
            signal.action == SignalAction.BUY
            and cash_available_usd is not None
            and normalized_trade > float(cash_available_usd) + 0.01
        ):
            return RiskCheckResult(allowed=False, reason="exceeds_cash")

        if signal.open_short:
            if self.config.live_trading_enabled and not short_book_known:
                return RiskCheckResult(allowed=False, reason="short_positions_unknown")
            if cash_available_usd is None:
                if self.config.live_trading_enabled:
                    return RiskCheckResult(allowed=False, reason="insufficient_cash_data")
            else:
                # Open short market value plus orders not yet in the position book.
                exposure = float(open_short_market_value_usd or 0.0)
                exposure += self._pending_short_notional(db, manager_id=manager_id)
                if exposure + normalized_trade > float(cash_available_usd) + 0.01:
                    return RiskCheckResult(allowed=False, reason="short_exceeds_cash")

        # Dashboard correct/add-leg is an intentional operator action; skip
        # idempotency guards that would block re-placing a failed/misparsed leg.
        if not admin_override:
            if self._tweet_already_traded(
                signal.source_tweet_id,
                db,
                manager_id=manager_id,
                ticker=ticker,
            ):
                return RiskCheckResult(
                    allowed=False,
                    reason=f"duplicate_tweet:{signal.source_tweet_id}:{ticker}",
                )

            # A cover closes risk the short already opened. The daily cap and
            # cooldown stay on the open so the same name is not re-shorted.
            if not signal.cover_short and self._daily_ticker_limit_reached(
                ticker, db, manager_id=manager_id
            ):
                return RiskCheckResult(allowed=False, reason=f"daily_limit:{ticker}")

            now = datetime.now(timezone.utc)

            cooldown_cutoff = now - timedelta(seconds=self.config.cooldown_seconds)
            recent_trade = None if signal.cover_short else db.execute(
                select(Trade)
                .where(
                    and_(
                        Trade.ticker == ticker,
                        Trade.manager_id == manager_id,
                        Trade.created_at >= cooldown_cutoff,
                    )
                )
                .order_by(Trade.created_at.desc())
                .limit(1)
            ).scalar_one_or_none()
            if recent_trade is not None:
                return RiskCheckResult(allowed=False, reason=f"cooldown_active:{ticker}")

            if not signal.cover_short:
                duplicate_cutoff = now - timedelta(seconds=self.config.duplicate_window_seconds)
                duplicate_filters = [
                    ParsedSignal.ticker == ticker,
                    ParsedSignal.action == signal.action,
                    ParsedSignal.manager_id == manager_id,
                    ParsedSignal.created_at >= duplicate_cutoff,
                ]
                if exclude_parsed_signal_id is not None:
                    duplicate_filters.append(ParsedSignal.id != exclude_parsed_signal_id)
                # An unexecuted low-confidence hold is not a prior order. A supervisor
                # confirm for that tweet must still be allowed through this check.
                duplicate_filters.append(
                    or_(
                        ParsedSignal.rejection_reason.is_(None),
                        ParsedSignal.rejection_reason.notin_(_NOT_A_PRIOR_ORDER),
                    )
                )
                duplicate_signal = db.execute(
                    select(ParsedSignal)
                    .where(and_(*duplicate_filters))
                    .order_by(ParsedSignal.created_at.desc())
                    .limit(1)
                ).scalar_one_or_none()
                if duplicate_signal is not None:
                    return RiskCheckResult(
                        allowed=False,
                        reason=f"duplicate_signal:{ticker}:{signal.action.value}",
                    )

        if signal.open_short:
            reason = short_size_reason or "short_open"
        elif signal.cover_short:
            reason = "short_cover"
        elif signal.action == SignalAction.SELL:
            pct = int(round((sell_fraction or 0) * 100))
            reason = f"sell_{pct}pct_portfolio"
        else:
            reason = self._buy_reason(signal, buy_conviction, normalized_trade)
        return RiskCheckResult(
            allowed=True,
            reason=reason,
            normalized_trade_usd=round(normalized_trade, 2),
            is_new_ticker=is_new_ticker,
            sell_fraction=sell_fraction,
            sell_quantity=sell_quantity,
        )

    def _size_short_open(
        self,
        signal: TradeSignal,
        *,
        ticker: str,
        portfolio: float,
        holding: BrokerHolding | None,
        min_notional: float,
    ) -> RiskCheckResult | tuple[float, float, str | None]:
        if holding is not None and holding.quantity > 0:
            return RiskCheckResult(allowed=False, reason=f"already_long:{ticker}")
        price = signal.entry_price
        if price is None or price <= 0:
            return RiskCheckResult(allowed=False, reason="missing_short_price")
        pct = signal.portfolio_allocation_pct
        if pct is None:
            pct = self.config.default_buy_allocation_pct
        notional = round(float(portfolio) * (float(pct) / 100.0), 2)
        if notional <= 0 or notional < min_notional:
            return RiskCheckResult(allowed=False, reason="invalid_short_size")
        quantity = notional / float(price)
        if quantity <= 0:
            return RiskCheckResult(allowed=False, reason="invalid_short_size")

        selective = self.config.selective_follow
        if selective is not None and selective.enabled and quantity < 1.0:
            decision = evaluate_signal(
                action=signal.action.value,
                ticker=ticker,
                raw_text=signal.raw_text,
                alloc_pct=float(pct),
                entry_price=float(price),
                open_short=True,
                portfolio_usd=portfolio,
                config=selective,
            )
            if not decision.allowed:
                return RiskCheckResult(
                    allowed=False, reason=decision.reason or "selective_short_fractional"
                )
            if decision.short_quantity is not None and decision.short_notional_usd is not None:
                return (
                    decision.short_notional_usd,
                    decision.short_quantity,
                    decision.reason or "selective_short_round_up",
                )

        return notional, quantity, None

    def _size_short_cover(
        self,
        signal: TradeSignal,
        *,
        ticker: str,
        portfolio: float,
        holding: BrokerHolding | None,
    ) -> RiskCheckResult | tuple[float, float]:
        if holding is None or holding.quantity >= 0:
            return RiskCheckResult(allowed=False, reason=f"no_short_to_cover:{ticker}")
        short_qty = abs(float(holding.quantity))
        price = signal.entry_price or holding.last_price
        if price is None or price <= 0:
            return RiskCheckResult(allowed=False, reason="missing_cover_price")
        requested = short_qty
        if signal.portfolio_allocation_pct is not None:
            notional = float(portfolio) * (float(signal.portfolio_allocation_pct) / 100.0)
            requested = min(short_qty, notional / float(price))
        elif signal.sell_fraction is not None and signal.sell_fraction > 0:
            requested = min(short_qty, short_qty * float(signal.sell_fraction))
        requested = min(requested, short_qty)
        if requested <= 0:
            return RiskCheckResult(allowed=False, reason="invalid_cover_size")
        return round(requested * float(price), 2), requested

    def _pending_short_notional(self, db: Session, *, manager_id: str) -> float:
        statuses = (
            _LIVE_PENDING_SHORT_STATUSES
            if self.config.live_trading_enabled
            else _PENDING_SHORT_STATUSES
        )
        amounts = db.execute(
            select(Trade.amount_usd)
            .join(ParsedSignal, Trade.parsed_signal_id == ParsedSignal.id)
            .where(
                ParsedSignal.open_short.is_(True),
                Trade.manager_id == manager_id,
                Trade.status.in_(statuses),
            )
        ).scalars().all()
        return float(sum(amount or 0.0 for amount in amounts))

    def _resolve_trade_size(
        self,
        *,
        signal: TradeSignal,
        recognized: bool,
        portfolio_value_usd: float,
        cash_available_usd: float | None,
        db: Session,
        manager_id: str,
    ) -> tuple[float, bool, BuyConviction]:
        if signal.action != SignalAction.BUY:
            return 0.0, False, BuyConviction.STANDARD

        conviction = signal.buy_conviction or BuyConviction.STANDARD
        allocation_pct = resolve_buy_allocation_pct(
            signal,
            conviction,
            default_buy_allocation_pct=self.config.default_buy_allocation_pct,
            standard_buy_allocation_pct_max=self.config.standard_buy_allocation_pct_max,
            reload_buy_allocation_pct_max=self.config.reload_buy_allocation_pct_max,
            thesis_buy_allocation_pct_min=self.config.thesis_buy_allocation_pct_min,
            thesis_buy_allocation_pct_max=self.config.thesis_buy_allocation_pct_max,
        )
        explicit_buy_sizing = signal.portfolio_allocation_pct is not None
        watch_mult = 1.0
        if signal.ticker and not explicit_buy_sizing:
            watch_mult = self._watchlist_multiplier(signal.ticker, db, manager_id=manager_id)

        target = resolve_buy_notional_usd(
            portfolio_value_usd=portfolio_value_usd,
            allocation_pct=allocation_pct,
            cash_available_usd=cash_available_usd,
            cash_buffer_pct=0.0 if explicit_buy_sizing else self.config.cash_buffer_pct,
            min_trade_notional_pct=self.config.min_trade_notional_pct,
            min_trade_notional_usd=self.config.min_trade_notional_usd,
            watchlist_multiplier=watch_mult,
        )
        return max(0.0, target), not recognized, conviction

    def _watchlist_multiplier(self, ticker: str, db: Session, *, manager_id: str) -> float:
        entry = self.watchlist.get(ticker, db, manager_id=manager_id)
        if entry is None:
            return 1.0
        from app.parsing.watch_conviction import WatchConviction, watch_size_multiplier

        try:
            conviction = WatchConviction(entry.watch_conviction)
        except ValueError:
            conviction = WatchConviction.STANDARD
        return watch_size_multiplier(conviction, entry.conviction_score)

    @staticmethod
    def _buy_reason(
        signal: TradeSignal,
        conviction: BuyConviction | None,
        normalized_trade: float,
    ) -> str:
        if signal.portfolio_allocation_pct is not None:
            pct = int(round(signal.portfolio_allocation_pct))
            return f"allocation_{pct}pct_{int(round(normalized_trade))}"
        if conviction == BuyConviction.THESIS:
            return f"thesis_sized_{int(round(normalized_trade))}"
        if conviction == BuyConviction.RELOAD:
            return "reload_sized"
        return "standard_sized"

    def _tweet_already_traded(
        self,
        source_tweet_id: str,
        db: Session,
        *,
        manager_id: str,
        ticker: str | None = None,
    ) -> bool:
        conditions = [
            ParsedSignal.source_tweet_id == source_tweet_id,
            Trade.manager_id == manager_id,
        ]
        if ticker:
            conditions.append(Trade.ticker == ticker.upper())
        existing = db.execute(
            select(Trade.id)
            .join(ParsedSignal, Trade.parsed_signal_id == ParsedSignal.id)
            .where(and_(*conditions))
            .limit(1)
        ).scalar_one_or_none()
        return existing is not None

    def _daily_ticker_limit_reached(self, ticker: str, db: Session, *, manager_id: str) -> bool:
        if self.config.max_trades_per_ticker_per_day <= 0:
            return False

        day_start = us_trading_day_start_utc()
        query = select(Trade.id).where(
            and_(
                Trade.ticker == ticker,
                Trade.manager_id == manager_id,
                Trade.created_at >= day_start,
            )
        )
        if not self.config.daily_limit_counts_simulation:
            query = query.where(Trade.simulation.is_(False))

        trades_today = db.execute(query).all()
        return len(trades_today) >= self.config.max_trades_per_ticker_per_day


def _is_us_symbol(ticker: str) -> bool:
    return "." not in ticker
