from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config.account_managers import AccountManagerConfig
from app.config.settings import Settings
from app.execution.broker import Broker
from app.execution.holdings import BrokerHolding
from app.execution.robinhood_broker import RobinhoodBroker
from app.models.db_models import OpenStopOrder, ParsedSignal, SignalAction
from app.models.schemas import BrokerOrderResult, IngestedTweet, TradeSignal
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
    ) -> None:
        self.config = config
        self.settings = settings
        self.broker = broker
        self.risk_manager = risk_manager
        self.session_factory = session_factory
        self.logger = logger
        self.trade_status_sync = trade_status_sync
        self.alert_service = alert_service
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
    ) -> ManagerExecutionResult:
        if self._paused or not self.config.enabled:
            return ManagerExecutionResult(
                manager_id=self.id,
                allowed=False,
                rejection_reason="manager_paused",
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
        if isinstance(self.broker, RobinhoodBroker):
            if signal.action == SignalAction.BUY:
                cash_available_usd = await asyncio.to_thread(self.broker.get_cash_available_usd)
            elif signal.action == SignalAction.SELL and signal.ticker:
                holding = await self._fetch_holding(signal.ticker)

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
                parsed_signal.rejection_reason = None if risk_result.allowed else risk_result.reason
                parsed_signal.target_portfolio_pct = signal.target_portfolio_pct
                parsed_signal.needs_review = False
                parsed_signal.review_reason = None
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
                    rejection_reason=None if risk_result.allowed else risk_result.reason,
                    watch_conviction=(
                        signal.watch_conviction.value if signal.watch_conviction is not None else None
                    ),
                    target_portfolio_pct=signal.target_portfolio_pct,
                    needs_review=signal.needs_review,
                    review_reason=signal.review_reason,
                    manager_id=self.id,
                )
                db.add(parsed_signal)
                db.flush()
                parsed_signal_id = parsed_signal.id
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

        if signal.action == SignalAction.SELL:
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

    async def _execute_order(
        self,
        action: SignalAction,
        ticker: str,
        amount_usd: float,
        *,
        sell_quantity: float | None = None,
    ) -> BrokerOrderResult:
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

    async def _fetch_holding(self, ticker: str) -> BrokerHolding | None:
        if not isinstance(self.broker, RobinhoodBroker):
            return None
        holding, error = await asyncio.to_thread(self.broker.get_holding, ticker)
        if error:
            self.logger.warning(
                "holdings_fetch_failed",
                extra={"event_type": "holdings", "manager_id": self.id, "ticker": ticker.upper(), "error": error},
            )
            return None
        return holding
