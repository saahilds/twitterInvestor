from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app.config.account_managers import AccountManagerConfig
from app.config.settings import Settings
from app.execution.broker import Broker
from app.execution.holdings import BrokerHolding
from app.execution.robinhood_broker import RobinhoodBroker
from app.models.db_models import OpenStopOrder, ParsedSignal, SignalAction, Tweet
from app.models.schemas import BrokerOrderResult, IngestedTweet, TradeSignal
from app.parsing.buy_conviction import BuyConviction, infer_buy_conviction
from app.risk.market_hours import (
    is_within_bot_active_hours,
    is_within_regular_market_hours,
    next_bot_active_open,
    next_extended_session_end_after,
)
from app.risk.risk_manager import RiskManager
from app.risk.sell_sizing import SellOrderSizing, resolve_sell_order
from app.services.stop_orders import (
    find_open_stop,
    mark_stop_cancelled,
    mark_stop_filled,
    mark_stop_replaced,
    record_open_stop,
)
from app.services.trade_recorder import create_trade_record
from app.services.trade_status import TradeStatusSync, trade_is_terminal
from app.services.alerts import AlertService
from app.execution.whole_share import WHOLE_SHARE_QTY_ZERO
from app.services.swing_position import open_swing_shares
from app.services.uncertain_tweets import HELD_FOR_SUPERVISOR, TRADE_HEADER_LOW_CONF

QUEUED_FOR_MARKET_OPEN = "queued_for_market_open"
QUEUED_FOR_EXTENDED_HOURS_RETRY = "queued_for_extended_hours_retry"
DEFERRED_QUEUED = "queued"
DEFERRED_EH_RETRY = "eh_retry"
DEFERRED_RELEASED = "released"
DEFERRED_EXPIRED = "expired"

# On deferred release, keep the row queued when these transient reasons fire.
_DEFERRED_RETRYABLE_PREFIXES = (
    "insufficient_cash",
    "insufficient_cash_data",
    "cooldown_active:",
    "holding_unavailable",
    "outside_market_hours",
)

_HARD_BROKER_FAIL_STATUSES = frozenset({"failed", "rejected"})


def _cap_holding_to_swing(holding: BrokerHolding, swing_shares: float) -> BrokerHolding:
    """Sell at most the swing lot, and never more than the account currently holds."""
    capped = min(max(0.0, holding.quantity), max(0.0, swing_shares))
    if holding.quantity <= 0:
        scale = 0.0
    else:
        scale = capped / holding.quantity
    market = holding.market_value * scale if holding.market_value is not None else None
    return BrokerHolding(
        ticker=holding.ticker,
        quantity=capped,
        average_cost=holding.average_cost,
        last_price=holding.last_price,
        market_value=market,
        cost_basis=holding.cost_basis * scale,
        unrealized_pnl=(holding.unrealized_pnl * scale) if holding.unrealized_pnl is not None else None,
        unrealized_pnl_pct=holding.unrealized_pnl_pct,
    )


def _is_whole_share_zero(order_result: BrokerOrderResult) -> bool:
    raw = order_result.raw_response or {}
    parts = [order_result.error_message or "", str(raw.get("error") or "")]
    return WHOLE_SHARE_QTY_ZERO in " ".join(parts)


_EH_RETRY_SKIP_ERROR_MARKERS = (
    "holding_unavailable",
    "missing_sell_quantity",
    "below_minimum_notional",
)


@dataclass(slots=True)
class ManagerExecutionResult:
    manager_id: str
    parsed_signal_id: int | None = None
    trade_id: int | None = None
    allowed: bool = False
    rejection_reason: str | None = None


class AccountManager:
    """Per-account trading manager with its own broker and risk scope."""

    def __init__(
        self,
        config: AccountManagerConfig,
        settings: Settings,
        broker: Broker,
        risk_manager: RiskManager,
        session_factory: Callable[[], Session],
        logger: logging.Logger,
        trade_status_sync: TradeStatusSync | None = None,
        alert_service: AlertService | None = None,
        grokbot_webhook: object | None = None,
    ) -> None:
        self.config = config
        self.settings = settings
        self.broker = broker
        self.risk_manager = risk_manager
        self.session_factory = session_factory
        self.logger = logger
        self.trade_status_sync = trade_status_sync
        self.alert_service = alert_service
        self.grokbot_webhook = grokbot_webhook
        self._paused = False

    @property
    def id(self) -> str:
        return self.config.id

    @property
    def account_number(self) -> str | None:
        if isinstance(self.broker, RobinhoodBroker):
            return self.broker._account_number
        return None

    def pause(self) -> None:
        self._paused = True

    def resume(self) -> None:
        self._paused = False

    @property
    def paused(self) -> bool:
        return self._paused

    async def evaluate_and_execute(
        self,
        signal: TradeSignal,
        tweet: IngestedTweet,
        *,
        as_of: datetime | None = None,
        reuse_parsed_signal_id: int | None = None,
        admin_override: bool = False,
        source: str = "parser",
        rationale: str | None = None,
        allow_defer: bool = True,
    ) -> ManagerExecutionResult:
        if self._paused or not self.config.enabled:
            return ManagerExecutionResult(
                manager_id=self.id,
                allowed=False,
                rejection_reason="manager_paused",
            )

        if not admin_override:
            from app.parsing.tweet_text import order_block_reason

            block = order_block_reason(tweet.text, text_truncated=bool(tweet.text_truncated))
            if block == "tweet_truncated":
                signal.needs_review = True
                signal.review_reason = block
                return await self.record_held_signal(signal, tweet, rejection_reason=block)
            if block:
                return ManagerExecutionResult(
                    manager_id=self.id,
                    allowed=False,
                    rejection_reason=block,
                )

        if signal.action == SignalAction.STOP_LOSS:
            return await self._place_or_replace_stop(
                signal,
                tweet,
                reuse_parsed_signal_id=reuse_parsed_signal_id,
            )
        if signal.action == SignalAction.STOPPED_OUT:
            return await self._confirm_stopped_out(
                signal,
                tweet,
                reuse_parsed_signal_id=reuse_parsed_signal_id,
            )

        cash_available_usd = None
        # CK sleeve notional for % sizing — never full RH equity.
        portfolio_value_usd = self.settings.resolved_ck_portfolio_usd
        holding: BrokerHolding | None = None
        open_short_market_value_usd = 0.0
        short_book_known = True
        needs_cash = signal.action == SignalAction.BUY or signal.open_short
        if isinstance(self.broker, RobinhoodBroker) and needs_cash:
            cash_available_usd = await asyncio.to_thread(self.broker.get_cash_available_usd)
        needs_holding = signal.action == SignalAction.SELL or signal.open_short or signal.cover_short
        if signal.ticker and needs_holding and callable(getattr(self.broker, "get_holding", None)):
            holding = await self._fetch_holding(signal.ticker)
        if signal.open_short:
            open_short_market_value_usd, short_book_known = await self._short_book_market_value()

        if (
            signal.action == SignalAction.SELL
            and not signal.open_short
            and signal.ticker
            and holding is not None
        ):
            sleeve_shares = self._sleeve_shares(signal.ticker)
            if sleeve_shares is not None:
                holding = _cap_holding_to_swing(holding, sleeve_shares)

        if signal.swing_exit and signal.action == SignalAction.SELL and signal.ticker:
            with self.session_factory() as db:
                swing_shares = open_swing_shares(
                    db, ticker=signal.ticker, manager_id=self.id
                )
            if swing_shares is None or swing_shares <= 0 or holding is None:
                signal.needs_review = True
                signal.review_reason = "swing_exit_unmatched"
                held = await self.record_held_signal(
                    signal,
                    tweet,
                    rejection_reason="swing_exit_unmatched",
                )
                self._emit_swing_exit_hold(signal, tweet)
                return held
            holding = _cap_holding_to_swing(holding, swing_shares)

        # Admin correct/add uses wall-clock so GTC can place outside RTH.
        # Worker path keeps tweet.posted_at so catch-up does not backfill after hours.
        risk_as_of = as_of if as_of is not None else tweet.posted_at

        with self.session_factory() as db:
            risk_result = self.risk_manager.evaluate(
                signal,
                db,
                manager_id=self.id,
                cash_available_usd=cash_available_usd,
                portfolio_value_usd=portfolio_value_usd,
                holding=holding,
                as_of=risk_as_of,
                admin_override=admin_override,
                exclude_parsed_signal_id=reuse_parsed_signal_id,
                open_short_market_value_usd=open_short_market_value_usd,
                short_book_known=short_book_known,
            )
            # Queue outside bot-active hours (Mon–Fri 7:00–20:00 ET). Inside that
            # window place with the live RH session (regular / extended).
            session_clock = as_of if as_of is not None else datetime.now(timezone.utc)
            outside_bot_hours = (
                self.settings.trading_window_enabled
                and not is_within_bot_active_hours(session_clock)
            )
            if (
                not allow_defer
                and outside_bot_hours
                and signal.action in {SignalAction.BUY, SignalAction.SELL}
                and not admin_override
            ):
                return ManagerExecutionResult(
                    manager_id=self.id,
                    allowed=False,
                    rejection_reason="outside_trading_window",
                )

            should_queue = (
                allow_defer
                and outside_bot_hours
                and self.settings.defer_outside_market_hours
                and signal.action in {SignalAction.BUY, SignalAction.SELL}
                and reuse_parsed_signal_id is None
                and not admin_override
            )
            rejection_reason = None if risk_result.allowed else risk_result.reason
            deferred_status = None
            deferred_expires_at = None
            if should_queue:
                rejection_reason = QUEUED_FOR_MARKET_OPEN
                deferred_status = DEFERRED_QUEUED
                # Expire at 8:00 PM ET on the next bot-active day.
                wake = next_bot_active_open(session_clock)
                deferred_expires_at = next_extended_session_end_after(wake).astimezone(
                    timezone.utc
                )

            if reuse_parsed_signal_id is not None:
                parsed_signal = db.execute(
                    select(ParsedSignal).where(ParsedSignal.id == reuse_parsed_signal_id)
                ).scalar_one_or_none()
                if parsed_signal is None:
                    return ManagerExecutionResult(
                        manager_id=self.id,
                        allowed=False,
                        rejection_reason="signal_not_found",
                    )
                parsed_signal.ticker = signal.ticker
                parsed_signal.action = signal.action
                parsed_signal.confidence = signal.confidence
                parsed_signal.strength = signal.strength
                parsed_signal.score = signal.score
                parsed_signal.raw_text = signal.raw_text
                parsed_signal.suggested_trade_usd = signal.suggested_trade_usd
                parsed_signal.target_portfolio_pct = signal.target_portfolio_pct
                parsed_signal.portfolio_allocation_pct = signal.portfolio_allocation_pct
                parsed_signal.sell_fraction = signal.sell_fraction
                parsed_signal.sell_sizing_explicit = signal.sell_sizing_explicit
                parsed_signal.open_short = bool(signal.open_short)
                parsed_signal.cover_short = bool(signal.cover_short)
                parsed_signal.entry_price = signal.entry_price
                parsed_signal.buy_conviction = (
                    signal.buy_conviction.value if signal.buy_conviction is not None else None
                )
                parsed_signal.needs_review = False
                parsed_signal.review_reason = None
                if source != "parser":
                    parsed_signal.source = source
                if rationale:
                    parsed_signal.rationale = rationale
                if should_queue:
                    parsed_signal.rejection_reason = QUEUED_FOR_MARKET_OPEN
                    parsed_signal.deferred_status = DEFERRED_QUEUED
                    parsed_signal.deferred_expires_at = deferred_expires_at
                elif risk_result.allowed:
                    parsed_signal.rejection_reason = None
                    # Keep queued/eh_retry until the broker place succeeds (or EH
                    # is scheduled). Marking released here left failed places as
                    # "released" with a null rejection_reason.
                else:
                    parsed_signal.rejection_reason = rejection_reason
                    prior_deferred = parsed_signal.deferred_status
                    if prior_deferred == DEFERRED_QUEUED:
                        if _is_deferred_retryable(rejection_reason):
                            # Keep queued so the next open/maintenance pass retries.
                            parsed_signal.deferred_status = DEFERRED_QUEUED
                        else:
                            parsed_signal.deferred_status = None
                    elif prior_deferred == DEFERRED_EH_RETRY:
                        # One EH attempt only — do not re-queue after another risk fail.
                        parsed_signal.deferred_status = None
                parsed_signal_id = parsed_signal.id
                db.commit()
            else:
                parsed_signal = ParsedSignal(
                    tweet_pk=tweet.tweet_pk,
                    source_tweet_id=signal.source_tweet_id,
                    ticker=signal.ticker,
                    action=signal.action,
                    confidence=signal.confidence,
                    strength=signal.strength,
                    score=signal.score,
                    raw_text=signal.raw_text,
                    suggested_trade_usd=signal.suggested_trade_usd,
                    rejection_reason=rejection_reason,
                    watch_conviction=(
                        signal.watch_conviction.value if signal.watch_conviction is not None else None
                    ),
                    buy_conviction=(
                        signal.buy_conviction.value if signal.buy_conviction is not None else None
                    ),
                    target_portfolio_pct=signal.target_portfolio_pct,
                    portfolio_allocation_pct=signal.portfolio_allocation_pct,
                    sell_fraction=signal.sell_fraction,
                    sell_sizing_explicit=signal.sell_sizing_explicit,
                    open_short=bool(signal.open_short),
                    cover_short=bool(signal.cover_short),
                    entry_price=signal.entry_price,
                    deferred_status=deferred_status,
                    deferred_expires_at=deferred_expires_at,
                    needs_review=signal.needs_review,
                    review_reason=signal.review_reason,
                    manager_id=self.id,
                    source=source,
                    rationale=rationale,
                )
                db.add(parsed_signal)
                db.flush()
                parsed_signal_id = parsed_signal.id
                db.commit()

            if should_queue:
                self.logger.info(
                    "signal_queued_for_market_open",
                    extra={
                        "event_type": "signal_queued",
                        "manager_id": self.id,
                        "tweet_id": tweet.tweet_id,
                        "ticker": signal.ticker,
                        "action": signal.action.value,
                        "expires_at": deferred_expires_at.isoformat()
                        if deferred_expires_at
                        else None,
                        "portfolio_allocation_pct": signal.portfolio_allocation_pct,
                    },
                )
                return ManagerExecutionResult(
                    manager_id=self.id,
                    parsed_signal_id=parsed_signal_id,
                    allowed=False,
                    rejection_reason=QUEUED_FOR_MARKET_OPEN,
                )

            if risk_result.allowed and not admin_override and not should_queue:
                price_hold = await self._price_guard_reason(signal, tweet)
                if price_hold:
                    risk_result = risk_result.model_copy(
                        update={"allowed": False, "reason": price_hold}
                    )
                    parsed_signal = db.execute(
                        select(ParsedSignal).where(ParsedSignal.id == parsed_signal_id)
                    ).scalar_one()
                    parsed_signal.needs_review = True
                    parsed_signal.review_reason = price_hold
                    parsed_signal.rejection_reason = price_hold
                    db.commit()

            if not risk_result.allowed:
                if signal.action not in {SignalAction.IGNORE, SignalAction.WATCH}:
                    self.logger.info(
                        "signal_rejected",
                        extra={
                            "event_type": "signal_rejected",
                            "manager_id": self.id,
                            "tweet_id": tweet.tweet_id,
                            "ticker": signal.ticker,
                            "action": signal.action.value,
                            "reason": risk_result.reason,
                            "portfolio_allocation_pct": signal.portfolio_allocation_pct,
                            "portfolio_value_usd": portfolio_value_usd,
                            "normalized_trade_usd": risk_result.normalized_trade_usd,
                        },
                    )
                    if self.alert_service and self.alert_service.should_alert_rejection(
                        risk_result.reason
                    ):
                        await self.alert_service.send(
                            "signal_rejected",
                            {
                                "manager_id": self.id,
                                "tweet_id": tweet.tweet_id,
                                "ticker": signal.ticker,
                                "action": signal.action.value,
                                "reason": risk_result.reason,
                            },
                            key=f"{self.id}:{signal.ticker}:{risk_result.reason}",
                        )
                return ManagerExecutionResult(
                    manager_id=self.id,
                    parsed_signal_id=parsed_signal_id,
                    allowed=False,
                    rejection_reason=risk_result.reason,
                )

        trade_amount = risk_result.normalized_trade_usd or 0.0
        sell_quantity = risk_result.sell_quantity

        if signal.action == SignalAction.SELL and not signal.open_short:
            if signal.swing_exit and holding is not None:
                from app.risk.portfolio_sizing import resolve_max_sell_notional_usd
                from app.risk.sell_sizing import resolve_sell_order

                max_sell_notional = max(
                    self.risk_manager.config.min_sell_notional_usd,
                    resolve_max_sell_notional_usd(
                        portfolio_value_usd,
                        self.risk_manager.config.max_sell_notional_pct,
                    ),
                )
                live_sell = resolve_sell_order(
                    holding,
                    risk_result.sell_fraction or 1.0,
                    max_trade_size_usd=max_sell_notional,
                    min_trade_notional_usd=self.risk_manager.config.min_sell_notional_usd,
                )
            else:
                live_sell = await self._resolve_live_sell_order(
                    signal.ticker or "",
                    risk_result.sell_fraction or 1.0,
                )
            if live_sell is None:
                order_result = BrokerOrderResult(
                    status="failed",
                    simulation=not self.settings.live_trading_enabled,
                    raw_response={
                        "error": "holding_unavailable_for_sell",
                        "ticker": signal.ticker,
                    },
                )
                trade_amount = 0.0
                sell_quantity = None
            else:
                trade_amount = live_sell.amount_usd
                sell_quantity = live_sell.quantity
                if (
                    risk_result.sell_quantity is not None
                    and abs(live_sell.quantity - risk_result.sell_quantity) > 0.0001
                ):
                    self.logger.info(
                        "sell_quantity_refreshed_from_holdings",
                        extra={
                            "event_type": "sell_sizing",
                            "manager_id": self.id,
                            "ticker": signal.ticker,
                            "risk_quantity": risk_result.sell_quantity,
                            "live_quantity": live_sell.quantity,
                        },
                    )
                order_result = await self._execute_order(
                    signal.action,
                    signal.ticker or "",
                    trade_amount,
                    sell_quantity=sell_quantity,
                )
        else:
            order_result = await self._execute_order(
                signal.action,
                signal.ticker or "",
                trade_amount,
                sell_quantity=sell_quantity,
                open_short=bool(signal.open_short),
                cover_short=bool(signal.cover_short),
                limit_price=signal.entry_price
                or (holding.last_price if signal.cover_short and holding is not None else None),
            )

        with self.session_factory() as db:
            trade = create_trade_record(
                parsed_signal_id=parsed_signal_id,
                source_tweet_id=signal.source_tweet_id,
                ticker=signal.ticker or "",
                action=signal.action,
                amount_usd=trade_amount,
                order_result=order_result,
                order_execution_mode=self.settings.order_execution_mode,
                manager_id=self.id,
                source=source,
                rationale=rationale,
            )
            db.add(trade)
            db.commit()
            db.refresh(trade)

            if (
                self.trade_status_sync is not None
                and not trade.simulation
                and trade.broker_order_id
                and not trade_is_terminal(trade.status)
            ):
                await self.trade_status_sync.refresh(db, trade)
                db.commit()
                db.refresh(trade)
                order_result_status = trade.status
                fill_price = trade.fill_price
                limit_price = trade.limit_price
            else:
                order_result_status = trade.status
                fill_price = trade.fill_price
                limit_price = trade.limit_price

        if order_result.status != "failed":
            event_type = "trade_executed" if order_result.simulation else "live_order_submitted"
            self.logger.info(
                event_type,
                extra={
                    "event_type": event_type,
                    "manager_id": self.id,
                    "tweet_id": tweet.tweet_id,
                    "ticker": signal.ticker,
                    "action": signal.action.value,
                    "amount_usd": trade_amount,
                    "status": order_result_status,
                    "simulation": order_result.simulation,
                    "broker_order_id": order_result.order_id,
                    "order_type": trade.order_type,
                    "limit_price": limit_price,
                    "fill_price": fill_price,
                    "quantity": trade.quantity,
                    "trade_id": trade.id,
                    "is_new_ticker": risk_result.is_new_ticker,
                    "sell_fraction": risk_result.sell_fraction,
                    "portfolio_allocation_pct": signal.portfolio_allocation_pct,
                    "portfolio_value_usd": portfolio_value_usd,
                    "buy_conviction": (
                        signal.buy_conviction.value if signal.buy_conviction else None
                    ),
                    "normalized_trade_usd": trade_amount,
                },
            )
            if (
                self.alert_service
                and not order_result.simulation
                and self.alert_service.on_live_trades
            ):
                await self.alert_service.send(
                    "live_order_submitted",
                    {
                        "manager_id": self.id,
                        "tweet_id": tweet.tweet_id,
                        "ticker": signal.ticker,
                        "action": signal.action.value,
                        "amount_usd": trade_amount,
                        "status": order_result_status,
                    },
                    key=f"trade:{trade.id}",
                )
        else:
            self.logger.info(
                "trade_failed",
                extra={
                    "event_type": "trade_failed",
                    "manager_id": self.id,
                    "tweet_id": tweet.tweet_id,
                    "ticker": signal.ticker,
                    "action": signal.action.value,
                    "error": order_result.error_message,
                },
            )
            if self.grokbot_webhook is not None and _is_whole_share_zero(order_result):
                emit = getattr(self.grokbot_webhook, "emit", None)
                if callable(emit):
                    emit(
                        WHOLE_SHARE_QTY_ZERO,
                        {
                            "ticker": signal.ticker,
                            "action": signal.action.value,
                            "amount_usd": trade_amount,
                            "tweet_id": tweet.tweet_id,
                            "reason": WHOLE_SHARE_QTY_ZERO,
                            "text": (
                                f"{signal.ticker} {signal.action.value} is below one share "
                                "after a fractional rejection. Nothing was sent."
                            ),
                        },
                        dedupe_key=f"{WHOLE_SHARE_QTY_ZERO}:{tweet.tweet_id}:{signal.ticker}",
                    )
            if self.alert_service and self.alert_service.on_worker_errors:
                await self.alert_service.send(
                    "trade_failed",
                    {
                        "manager_id": self.id,
                        "ticker": signal.ticker,
                        "action": signal.action.value,
                        "error": order_result.error_message,
                    },
                    key=f"fail:{self.id}:{tweet.tweet_id}",
                )

        # Day-first policy: hard broker fail during RTH → one EH retry after close.
        # Gate on risk_as_of (same clock as the day-session attempt). TTL uses
        # wall-clock so catch-up of an older RTH tweet gets tonight's EH window
        # instead of an already-expired tweet-time end. Uses refreshed trade
        # status when available (covers rejected-after-submit).
        terminal_status = order_result_status or order_result.status
        wall_now = datetime.now(timezone.utc)
        eh_scheduled = False
        if (
            signal.action in {SignalAction.BUY, SignalAction.SELL}
            and _should_schedule_eh_retry(order_result, terminal_status=terminal_status)
            and self.settings.order_extended_hours
            and is_within_regular_market_hours(risk_as_of)
        ):
            eh_scheduled = self._schedule_extended_hours_retry(
                parsed_signal_id,
                now=wall_now,
            )
            if eh_scheduled:
                self.logger.info(
                    "signal_queued_for_extended_hours_retry",
                    extra={
                        "event_type": "signal_queued",
                        "manager_id": self.id,
                        "tweet_id": tweet.tweet_id,
                        "ticker": signal.ticker,
                        "action": signal.action.value,
                        "parsed_signal_id": parsed_signal_id,
                        "status": terminal_status,
                        "error": order_result.error_message,
                    },
                )

        terminal = (terminal_status or "").lower()
        place_ok = terminal not in _HARD_BROKER_FAIL_STATUSES
        self._finalize_deferred_after_place(
            parsed_signal_id,
            success=place_ok,
            eh_scheduled=eh_scheduled,
        )

        if order_result.status != "failed" and signal.ticker:
            with self.session_factory() as db:
                self.risk_manager.registry.register(
                    signal.ticker,
                    db,
                    manager_id=self.id,
                    source_tweet_id=signal.source_tweet_id,
                )

        return ManagerExecutionResult(
            manager_id=self.id,
            parsed_signal_id=parsed_signal_id,
            trade_id=trade.id,
            allowed=True,
        )

    async def _place_or_replace_stop(
        self,
        signal: TradeSignal,
        tweet: IngestedTweet,
        *,
        reuse_parsed_signal_id: int | None = None,
    ) -> ManagerExecutionResult:
        ticker = (signal.ticker or "").upper()
        if not ticker:
            return ManagerExecutionResult(
                manager_id=self.id,
                allowed=False,
                rejection_reason="missing_ticker",
            )
        if signal.stop_price is None or signal.stop_price <= 0:
            return ManagerExecutionResult(
                manager_id=self.id,
                allowed=False,
                rejection_reason="stop_missing_price",
            )

        holding = await self._fetch_holding(ticker) if isinstance(self.broker, RobinhoodBroker) else None
        if holding is not None:
            sleeve_shares = self._sleeve_shares(ticker)
            if sleeve_shares is not None:
                holding = _cap_holding_to_swing(holding, sleeve_shares)
        quantity = None
        if holding is not None and holding.quantity > 0:
            fraction = signal.sell_fraction if signal.sell_fraction is not None else 1.0
            quantity = round(holding.quantity * max(0.0, min(1.0, fraction)), 6)
        if quantity is None or quantity <= 0:
            # Paper path without holdings: still record intent with unknown qty.
            quantity = None

        with self.session_factory() as db:
            if reuse_parsed_signal_id is not None:
                parsed = db.execute(
                    select(ParsedSignal).where(ParsedSignal.id == reuse_parsed_signal_id)
                ).scalar_one_or_none()
                if parsed is None:
                    return ManagerExecutionResult(
                        manager_id=self.id,
                        allowed=False,
                        rejection_reason="signal_not_found",
                    )
                parsed.action = SignalAction.STOP_LOSS
                parsed.ticker = ticker
                parsed.raw_text = signal.raw_text
                parsed.needs_review = False
                parsed.review_reason = None
                parsed.rejection_reason = None
                parsed_signal_id = parsed.id
                db.commit()
            else:
                parsed = ParsedSignal(
                    tweet_pk=tweet.tweet_pk,
                    source_tweet_id=signal.source_tweet_id,
                    ticker=ticker,
                    action=SignalAction.STOP_LOSS,
                    confidence=signal.confidence,
                    strength=signal.strength,
                    score=signal.score,
                    raw_text=signal.raw_text,
                    suggested_trade_usd=0.0,
                    needs_review=False,
                    manager_id=self.id,
                )
                db.add(parsed)
                db.flush()
                parsed_signal_id = parsed.id
                db.commit()

            existing = find_open_stop(db, manager_id=self.id, ticker=ticker)
            existing_id = existing.id if existing is not None else None
            existing_order_id = existing.broker_order_id if existing is not None else None

        live_qty = quantity if quantity and quantity > 0 else 0.0
        # Live RH requires a real holding; paper/mock may use a placeholder qty.
        using_live_broker = isinstance(self.broker, RobinhoodBroker)
        live_stops = bool(
            using_live_broker
            and self.settings.live_trading_enabled
            and getattr(self.settings, "enable_live_stop_orders", False)
        )
        if live_stops and live_qty <= 0:
            return ManagerExecutionResult(
                manager_id=self.id,
                parsed_signal_id=parsed_signal_id,
                allowed=False,
                rejection_reason=f"not_in_portfolio:{ticker}",
            )
        place_qty = live_qty if live_qty > 0 else 1.0

        if existing_order_id and using_live_broker:
            await self.broker.cancel_order(existing_order_id)

        if using_live_broker:
            order_result = await self.broker.sell_stop_loss(ticker, place_qty, signal.stop_price)
        else:
            order_result = BrokerOrderResult(
                status="simulated",
                order_id=f"sim-stop-{ticker.lower()}",
                simulation=True,
                quantity=place_qty,
                order_type="stop_loss",
                limit_price=signal.stop_price,
            )

        new_stop_id: int | None = None
        with self.session_factory() as db:
            if order_result.status == "failed":
                if existing_id is not None:
                    prior_row = db.execute(
                        select(OpenStopOrder).where(OpenStopOrder.id == existing_id)
                    ).scalar_one_or_none()
                    if prior_row is not None:
                        mark_stop_cancelled(db, prior_row)
                parsed = db.execute(
                    select(ParsedSignal).where(ParsedSignal.id == parsed_signal_id)
                ).scalar_one()
                parsed.rejection_reason = order_result.error_message or "stop_place_failed"
                parsed.needs_review = True
                parsed.review_reason = "stop_place_failed"
                db.commit()
            else:
                new_stop = record_open_stop(
                    db,
                    manager_id=self.id,
                    ticker=ticker,
                    stop_price=signal.stop_price,
                    quantity=place_qty,
                    sell_fraction=signal.sell_fraction,
                    broker_order_id=order_result.order_id,
                    simulation=bool(order_result.simulation),
                    source_tweet_id=signal.source_tweet_id,
                    parsed_signal_id=parsed_signal_id,
                )
                new_stop_id = new_stop.id
                if existing_id is not None:
                    prior_row = db.execute(
                        select(OpenStopOrder).where(OpenStopOrder.id == existing_id)
                    ).scalar_one_or_none()
                    if prior_row is not None:
                        mark_stop_replaced(db, prior_row, replaced_by_id=new_stop.id)

        if order_result.status == "failed":
            if self.alert_service:
                await self.alert_service.send(
                    "trade_failed",
                    {
                        "manager_id": self.id,
                        "ticker": ticker,
                        "action": "STOP_LOSS",
                        "error": order_result.error_message,
                    },
                    key=f"stopfail:{self.id}:{ticker}",
                )
            return ManagerExecutionResult(
                manager_id=self.id,
                parsed_signal_id=parsed_signal_id,
                allowed=False,
                rejection_reason=order_result.error_message or "stop_place_failed",
            )

        if (
            self.alert_service
            and not order_result.simulation
            and self.alert_service.on_live_trades
            and new_stop_id is not None
        ):
            await self.alert_service.send(
                "live_order_submitted",
                {
                    "manager_id": self.id,
                    "tweet_id": tweet.tweet_id,
                    "ticker": ticker,
                    "action": "STOP_LOSS",
                    "amount_usd": None,
                    "status": order_result.status,
                },
                key=f"stop:{new_stop_id}",
            )

        return ManagerExecutionResult(
            manager_id=self.id,
            parsed_signal_id=parsed_signal_id,
            allowed=True,
        )

    async def _confirm_stopped_out(
        self,
        signal: TradeSignal,
        tweet: IngestedTweet,
        *,
        reuse_parsed_signal_id: int | None = None,
    ) -> ManagerExecutionResult:
        ticker = (signal.ticker or "").upper()
        with self.session_factory() as db:
            if reuse_parsed_signal_id is not None:
                parsed = db.execute(
                    select(ParsedSignal).where(ParsedSignal.id == reuse_parsed_signal_id)
                ).scalar_one_or_none()
                if parsed is None:
                    return ManagerExecutionResult(
                        manager_id=self.id,
                        allowed=False,
                        rejection_reason="signal_not_found",
                    )
                parsed.action = SignalAction.STOPPED_OUT
                parsed.ticker = ticker or parsed.ticker
                parsed.raw_text = signal.raw_text
                parsed_signal_id = parsed.id
            else:
                parsed = ParsedSignal(
                    tweet_pk=tweet.tweet_pk,
                    source_tweet_id=signal.source_tweet_id,
                    ticker=ticker or None,
                    action=SignalAction.STOPPED_OUT,
                    confidence=signal.confidence,
                    strength=signal.strength,
                    score=signal.score,
                    raw_text=signal.raw_text,
                    suggested_trade_usd=0.0,
                    manager_id=self.id,
                )
                db.add(parsed)
                db.flush()
                parsed_signal_id = parsed.id

            open_stop = (
                find_open_stop(db, manager_id=self.id, ticker=ticker) if ticker else None
            )
            if open_stop is not None:
                mark_stop_filled(db, open_stop)
                parsed.needs_review = False
                parsed.review_reason = None
                parsed.rejection_reason = None
                db.commit()
                return ManagerExecutionResult(
                    manager_id=self.id,
                    parsed_signal_id=parsed_signal_id,
                    allowed=True,
                )

            # No resting bot stop — flag for operator; fill may have been manual/RH-only.
            parsed.needs_review = True
            parsed.review_reason = "stopped_out_unmatched"
            parsed.rejection_reason = "stopped_out_no_open_stop"
            db.commit()

        if self.alert_service:
            await self.alert_service.send(
                "admin_action_needed",
                {
                    "manager_id": self.id,
                    "tweet_id": tweet.tweet_id,
                    "ticker": ticker,
                    "action": "STOPPED_OUT",
                    "reason": "stopped_out_no_open_stop",
                },
                key=f"stoppedout:{self.id}:{tweet.tweet_id}:{ticker}",
            )
        return ManagerExecutionResult(
            manager_id=self.id,
            parsed_signal_id=parsed_signal_id,
            allowed=False,
            rejection_reason="stopped_out_no_open_stop",
        )

    async def release_queued_signals(self, *, now: datetime | None = None) -> int:
        """Release deferred BUY/SELL rows.

        - ``queued``: place once bot-active hours open (Mon–Fri 7:00–20:00 ET).
        - ``eh_retry``: after a hard day-session fail, place once outside RTH
          with extended hours (never during RTH — RH rejects that mismatch).

        Past-due queues are expired even when the session is closed. Returns how
        many queued rows were released, retried, or expired.
        """
        if self._paused or not self.config.enabled:
            return 0

        moment = now or datetime.now(timezone.utc)
        bot_active = (
            not self.settings.trading_window_enabled
            or is_within_bot_active_hours(moment)
        )
        outside_rth = not is_within_regular_market_hours(moment)

        with self.session_factory() as db:
            rows = (
                db.execute(
                    select(ParsedSignal)
                    .options(selectinload(ParsedSignal.tweet))
                    .where(
                        ParsedSignal.manager_id == self.id,
                        ParsedSignal.deferred_status.in_(
                            [DEFERRED_QUEUED, DEFERRED_EH_RETRY]
                        ),
                        ParsedSignal.action.in_([SignalAction.BUY, SignalAction.SELL]),
                    )
                    .order_by(ParsedSignal.created_at.asc())
                )
                .scalars()
                .all()
            )
            pending = [
                (row.id, row.deferred_status, row.deferred_expires_at, row.tweet)
                for row in rows
            ]

        handled = 0
        for signal_id, deferred_status, expires_at, tweet_row in pending:
            if expires_at is not None:
                expires = expires_at
                if expires.tzinfo is None:
                    expires = expires.replace(tzinfo=timezone.utc)
                if moment >= expires:
                    self._expire_queued_signal(signal_id, expected_status=deferred_status)
                    handled += 1
                    continue

            if tweet_row is None:
                continue

            if deferred_status == DEFERRED_QUEUED:
                if not self.settings.defer_outside_market_hours:
                    continue
                # Release during bot-active hours (Mon–Fri 7:00–20:00 ET).
                if not bot_active:
                    continue
            elif deferred_status == DEFERRED_EH_RETRY:
                if not self.settings.order_extended_hours:
                    continue
                # One EH retry only in Mon–Fri extended windows (7–9:30 / 16–20).
                # Idle maintenance still runs overnight; do not place all_day ATS.
                # Robinhood also rejects extendedHours=true during RTH.
                if not bot_active or not outside_rth:
                    continue
            else:
                continue

            signal = self._trade_signal_from_parsed(signal_id)
            if signal is None:
                continue
            ingested = _ingested_from_tweet(tweet_row)
            # EH retry follows a hard-failed day trade on the same tweet/ticker;
            # skip duplicate/daily guards so the one fallback can place.
            await self.evaluate_and_execute(
                signal,
                ingested,
                as_of=moment,
                reuse_parsed_signal_id=signal_id,
                admin_override=(deferred_status == DEFERRED_EH_RETRY),
            )
            handled += 1
        return handled

    def _finalize_deferred_after_place(
        self,
        parsed_signal_id: int,
        *,
        success: bool,
        eh_scheduled: bool,
    ) -> None:
        """Mark deferred rows released only after a successful place."""
        with self.session_factory() as db:
            row = db.get(ParsedSignal, parsed_signal_id)
            if row is None:
                return
            if row.deferred_status not in {DEFERRED_QUEUED, DEFERRED_EH_RETRY}:
                return
            if success:
                row.deferred_status = DEFERRED_RELEASED
                row.rejection_reason = None
            elif eh_scheduled:
                return
            else:
                row.deferred_status = None
            db.commit()

    def _schedule_extended_hours_retry(
        self,
        parsed_signal_id: int,
        *,
        now: datetime | None = None,
    ) -> bool:
        """Mark a day-session hard fail for one after-hours place attempt."""
        moment = now or datetime.now(timezone.utc)
        with self.session_factory() as db:
            row = db.get(ParsedSignal, parsed_signal_id)
            if row is None:
                return False
            if row.deferred_status == DEFERRED_EH_RETRY:
                return False
            if row.action not in {SignalAction.BUY, SignalAction.SELL}:
                return False
            row.deferred_status = DEFERRED_EH_RETRY
            row.rejection_reason = QUEUED_FOR_EXTENDED_HOURS_RETRY
            row.deferred_expires_at = next_extended_session_end_after(moment).astimezone(
                timezone.utc
            )
            db.commit()
        return True

    def _expire_queued_signal(
        self,
        parsed_signal_id: int,
        *,
        expected_status: str | None = None,
    ) -> None:
        with self.session_factory() as db:
            row = db.get(ParsedSignal, parsed_signal_id)
            if row is None:
                return
            if expected_status is not None and row.deferred_status != expected_status:
                return
            if row.deferred_status not in {DEFERRED_QUEUED, DEFERRED_EH_RETRY}:
                return
            row.deferred_status = DEFERRED_EXPIRED
            row.rejection_reason = "deferred_expired"
            db.commit()
        self.logger.info(
            "deferred_signal_expired",
            extra={
                "event_type": "signal_queued",
                "manager_id": self.id,
                "parsed_signal_id": parsed_signal_id,
            },
        )

    def _trade_signal_from_parsed(self, parsed_signal_id: int) -> TradeSignal | None:
        with self.session_factory() as db:
            row = db.get(ParsedSignal, parsed_signal_id)
            if row is None:
                return None
            buy_conviction = None
            if row.action == SignalAction.BUY:
                if row.buy_conviction:
                    try:
                        buy_conviction = BuyConviction(row.buy_conviction)
                    except ValueError:
                        buy_conviction = None
                if buy_conviction is None and row.raw_text:
                    buy_conviction = infer_buy_conviction(row.raw_text)
            return TradeSignal(
                source_tweet_id=row.source_tweet_id,
                ticker=row.ticker,
                action=row.action,
                confidence=row.confidence,
                strength=row.strength,
                score=row.score,
                raw_text=row.raw_text,
                suggested_trade_usd=row.suggested_trade_usd,
                portfolio_allocation_pct=row.portfolio_allocation_pct,
                sell_fraction=row.sell_fraction,
                target_portfolio_pct=row.target_portfolio_pct,
                sell_sizing_explicit=bool(row.sell_sizing_explicit),
                buy_conviction=buy_conviction,
                open_short=bool(getattr(row, "open_short", False)),
                cover_short=bool(getattr(row, "cover_short", False)),
                entry_price=getattr(row, "entry_price", None),
                needs_review=bool(row.needs_review),
                review_reason=row.review_reason,
            )

    async def record_held_signal(
        self,
        signal: TradeSignal,
        tweet: IngestedTweet,
        *,
        rejection_reason: str = HELD_FOR_SUPERVISOR,
    ) -> ManagerExecutionResult:
        """Persist a low-confidence Trade-header leg and do not place an order."""
        if self._paused or not self.config.enabled:
            return ManagerExecutionResult(
                manager_id=self.id,
                allowed=False,
                rejection_reason="manager_paused",
            )
        with self.session_factory() as db:
            parsed_signal = ParsedSignal(
                tweet_pk=tweet.tweet_pk,
                source_tweet_id=signal.source_tweet_id,
                ticker=signal.ticker,
                action=signal.action,
                confidence=signal.confidence,
                strength=signal.strength,
                score=signal.score,
                raw_text=signal.raw_text,
                suggested_trade_usd=signal.suggested_trade_usd,
                rejection_reason=rejection_reason,
                watch_conviction=(
                    signal.watch_conviction.value if signal.watch_conviction is not None else None
                ),
                buy_conviction=(
                    signal.buy_conviction.value if signal.buy_conviction is not None else None
                ),
                target_portfolio_pct=signal.target_portfolio_pct,
                portfolio_allocation_pct=signal.portfolio_allocation_pct,
                sell_fraction=signal.sell_fraction,
                sell_sizing_explicit=signal.sell_sizing_explicit,
                needs_review=True,
                review_reason=signal.review_reason or TRADE_HEADER_LOW_CONF,
                manager_id=self.id,
            )
            db.add(parsed_signal)
            db.flush()
            parsed_signal_id = parsed_signal.id
            db.commit()
        self.logger.info(
            "signal_held_for_supervisor",
            extra={
                "event_type": "signal_held",
                "manager_id": self.id,
                "tweet_id": tweet.tweet_id,
                "ticker": signal.ticker,
                "action": signal.action.value,
                "confidence": signal.confidence,
                "review_reason": signal.review_reason,
            },
        )
        return ManagerExecutionResult(
            manager_id=self.id,
            parsed_signal_id=parsed_signal_id,
            allowed=False,
            rejection_reason=rejection_reason,
        )

    async def record_watch(
        self,
        signal: TradeSignal,
        tweet: IngestedTweet,
    ) -> ManagerExecutionResult:
        if self._paused or not self.config.enabled:
            return ManagerExecutionResult(
                manager_id=self.id,
                allowed=False,
                rejection_reason="manager_paused",
            )
        if signal.ticker is None or signal.watch_conviction is None:
            return ManagerExecutionResult(
                manager_id=self.id,
                allowed=False,
                rejection_reason="invalid_watch_signal",
            )

        with self.session_factory() as db:
            parsed_signal = ParsedSignal(
                tweet_pk=tweet.tweet_pk,
                source_tweet_id=signal.source_tweet_id,
                ticker=signal.ticker,
                action=SignalAction.WATCH,
                confidence=signal.confidence,
                strength=signal.strength,
                score=signal.score,
                raw_text=signal.raw_text,
                suggested_trade_usd=0.0,
                rejection_reason=None,
                watch_conviction=signal.watch_conviction.value,
                needs_review=False,
                review_reason=None,
                manager_id=self.id,
            )
            db.add(parsed_signal)
            db.flush()
            parsed_signal_id = parsed_signal.id
            self.risk_manager.watchlist.upsert(
                signal.ticker,
                db,
                manager_id=self.id,
                watch_conviction=signal.watch_conviction,
                source_tweet_id=signal.source_tweet_id,
            )

        self.logger.info(
            "watch_signal_recorded",
            extra={
                "event_type": "watchlist",
                "manager_id": self.id,
                "tweet_id": tweet.tweet_id,
                "ticker": signal.ticker,
                "watch_conviction": signal.watch_conviction.value,
                "confidence": signal.confidence,
            },
        )
        return ManagerExecutionResult(
            manager_id=self.id,
            parsed_signal_id=parsed_signal_id,
            allowed=True,
        )

    async def _short_book_market_value(self) -> tuple[float, bool]:
        """Return (absolute market value of open shorts, whether the book was readable)."""
        getter = getattr(self.broker, "get_holdings", None)
        if not callable(getter):
            return 0.0, not self.settings.live_trading_enabled
        holdings, error = await asyncio.to_thread(getter)
        if error:
            return 0.0, False
        total = 0.0
        for row in holdings:
            if row.quantity >= 0:
                continue
            market_value = row.market_value
            if market_value is None and row.last_price is not None:
                market_value = row.quantity * row.last_price
            total += abs(market_value or 0.0)
        return total, True

    async def _execute_order(
        self,
        action: SignalAction,
        ticker: str,
        amount_usd: float,
        *,
        sell_quantity: float | None = None,
        open_short: bool = False,
        cover_short: bool = False,
        limit_price: float | None = None,
    ) -> BrokerOrderResult:
        if cover_short:
            buyer = getattr(self.broker, "buy_quantity", None)
            if (
                callable(buyer)
                and sell_quantity is not None
                and sell_quantity > 0
                and limit_price
            ):
                return await buyer(ticker, sell_quantity, limit_price)
            return BrokerOrderResult(
                status="failed",
                simulation=not self.settings.live_trading_enabled,
                raw_response={"error": "missing_cover_order", "ticker": ticker},
            )
        if action == SignalAction.BUY:
            if self.settings.order_execution_mode == "limit_at_ask":
                return await self.broker.buy_limit_at_ask(ticker=ticker, amount_usd=amount_usd)
            return await self.broker.buy_market(ticker=ticker, amount_usd=amount_usd)
        if action == SignalAction.SELL:
            if sell_quantity is None or sell_quantity <= 0:
                return BrokerOrderResult(
                    status="failed",
                    simulation=not self.settings.live_trading_enabled,
                    raw_response={"error": "missing_sell_quantity", "ticker": ticker},
                )
            if open_short:
                seller = getattr(self.broker, "sell_limit", None)
                if callable(seller) and limit_price:
                    return await seller(ticker, sell_quantity, limit_price)
                return BrokerOrderResult(
                    status="failed",
                    simulation=not self.settings.live_trading_enabled,
                    raw_response={"error": "missing_short_limit", "ticker": ticker},
                )
            return await self.broker.sell_market(
                ticker=ticker,
                quantity=sell_quantity,
                amount_usd=amount_usd,
            )

        raise ValueError(f"Unsupported signal action for execution: {action}")

    async def _resolve_live_sell_order(
        self,
        ticker: str,
        sell_fraction: float,
    ) -> SellOrderSizing | None:
        """Re-fetch Robinhood holdings and size the sell from the live position."""
        if not isinstance(self.broker, RobinhoodBroker):
            return None

        holding, error = await asyncio.to_thread(self.broker.get_holding, ticker)
        if error:
            self.logger.warning(
                "holdings_fetch_failed",
                extra={
                    "event_type": "holdings",
                    "manager_id": self.id,
                    "ticker": ticker.upper(),
                    "error": error,
                },
            )
            return None
        if holding is None or holding.quantity <= 0:
            return None
        sleeve_shares = self._sleeve_shares(ticker)
        if sleeve_shares is None or sleeve_shares <= 0:
            return None
        holding = _cap_holding_to_swing(holding, sleeve_shares)
        if holding.quantity <= 0:
            return None

        portfolio_value = await self._fetch_portfolio_value()
        from app.risk.portfolio_sizing import resolve_max_sell_notional_usd

        max_sell_notional = max(
            self.risk_manager.config.min_sell_notional_usd,
            resolve_max_sell_notional_usd(
                portfolio_value,
                self.risk_manager.config.max_sell_notional_pct,
            ),
        )
        return resolve_sell_order(
            holding,
            sell_fraction,
            max_trade_size_usd=max_sell_notional,
            min_trade_notional_usd=self.risk_manager.config.min_sell_notional_usd,
        )

    async def _fetch_portfolio_value(self) -> float:
        """Return CK sleeve notional for % math (legacy helper name kept for callers)."""
        return self.settings.resolved_ck_portfolio_usd

    def _emit_swing_exit_hold(self, signal: TradeSignal, tweet: IngestedTweet) -> None:
        hook = self.grokbot_webhook
        emit = getattr(hook, "emit", None)
        if not callable(emit):
            return
        emit(
            "uncertain_tweet",
            {
                "tweet_id": tweet.tweet_id,
                "tweet_url": f"https://x.com/{tweet.account}/status/{tweet.tweet_id}",
                "tweet_text": tweet.text,
                "posted_at": tweet.posted_at.isoformat(),
                "ingested_at": tweet.fetched_at.isoformat(),
                "bot_parse": {
                    "action": "SELL",
                    "tickers": [signal.ticker],
                    "confidence": signal.confidence,
                    "sell_fraction": signal.sell_fraction,
                    "rejection_reason": "swing_exit_unmatched",
                },
            },
            dedupe_key=f"uncertain_tweet:{tweet.tweet_id}:swing_exit",
        )

    def _include_simulation_lots(self) -> bool:
        return not (
            isinstance(self.broker, RobinhoodBroker) and self.settings.live_trading_enabled
        )

    def _sleeve_shares(self, ticker: str) -> float | None:
        from app.portfolio.sleeve_shares import sleeve_position

        try:
            with self.session_factory() as db:
                position = sleeve_position(
                    db,
                    manager_id=self.id,
                    ticker=ticker,
                    include_simulation=self._include_simulation_lots(),
                )
                return max(0.0, position.shares_held)
        except Exception:
            self.logger.warning(
                "sleeve_shares_unavailable",
                extra={"event_type": "holdings", "manager_id": self.id, "ticker": ticker.upper()},
            )
            return None

    def _sleeve_average_cost(self, ticker: str) -> float | None:
        from app.portfolio.sleeve_shares import sleeve_position

        try:
            with self.session_factory() as db:
                position = sleeve_position(
                    db,
                    manager_id=self.id,
                    ticker=ticker,
                    include_simulation=self._include_simulation_lots(),
                )
                if position.shares_held <= 0 or position.avg_cost_basis <= 0:
                    return None
                return position.avg_cost_basis
        except Exception:
            return None

    async def _price_guard_reason(self, signal: TradeSignal, tweet: IngestedTweet) -> str | None:
        if not isinstance(self.broker, RobinhoodBroker):
            return None
        if signal.action not in {SignalAction.BUY, SignalAction.SELL}:
            return None
        if signal.open_short or signal.cover_short or not signal.ticker:
            return None
        from app.parsing.stated_fill import extract_stated_fill_price
        from app.risk.price_guard import buy_price_decision, sell_price_decision

        stated = signal.entry_price or extract_stated_fill_price(
            tweet.text or signal.raw_text,
            signal.ticker,
            signal.action.value,
        )
        if stated is None:
            return None
        quote_fn = getattr(self.broker, "get_quote", None)
        if not callable(quote_fn):
            return "price_quote_unavailable"
        try:
            bid, ask = await asyncio.to_thread(quote_fn, signal.ticker)
        except Exception:
            return "price_quote_unavailable"
        if signal.action == SignalAction.BUY:
            decision = buy_price_decision(ask=ask, stated_price=stated)
        else:
            decision = sell_price_decision(
                bid=bid,
                stated_price=stated,
                average_cost=self._sleeve_average_cost(signal.ticker),
            )
        if decision.allowed:
            return None
        return decision.reason

    async def _fetch_holding(self, ticker: str) -> BrokerHolding | None:
        getter = getattr(self.broker, "get_holding", None)
        if not callable(getter):
            return None
        holding, error = await asyncio.to_thread(getter, ticker)
        if error:
            self.logger.warning(
                "holdings_fetch_failed",
                extra={"event_type": "holdings", "manager_id": self.id, "ticker": ticker.upper(), "error": error},
            )
            return None
        return holding


def _is_deferred_retryable(reason: str | None) -> bool:
    if not reason:
        return False
    return any(reason == prefix or reason.startswith(prefix) for prefix in _DEFERRED_RETRYABLE_PREFIXES)


def _eh_retry_error_allowed(order_result: BrokerOrderResult) -> bool:
    """False for fails that extended hours cannot fix (no position, bad size, …)."""
    blob = " ".join(
        str(part)
        for part in (
            order_result.error_message,
            order_result.raw_response,
        )
        if part
    ).lower()
    return not any(marker in blob for marker in _EH_RETRY_SKIP_ERROR_MARKERS)


def _should_schedule_eh_retry(
    order_result: BrokerOrderResult,
    *,
    terminal_status: str | None = None,
) -> bool:
    """True when a day-session broker hard-fail is worth one extended-hours retry.

    ``terminal_status`` may come from a post-submit status refresh (e.g. rejected
    after Robinhood accepted an order id) while ``order_result.status`` is still
    ``submitted``.
    """
    status = terminal_status or order_result.status
    if status not in _HARD_BROKER_FAIL_STATUSES:
        return False
    return _eh_retry_error_allowed(order_result)


def _ingested_from_tweet(tweet: Tweet) -> IngestedTweet:
    return IngestedTweet(
        tweet_pk=tweet.id,
        tweet_id=tweet.tweet_id,
        account=tweet.account,
        text=tweet.text,
        posted_at=tweet.posted_at,
        fetched_at=tweet.fetched_at,
        is_reply=tweet.is_reply,
        is_retweet=tweet.is_retweet,
        text_truncated=bool(getattr(tweet, "text_truncated", False)),
    )
