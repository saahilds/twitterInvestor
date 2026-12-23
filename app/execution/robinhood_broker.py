from __future__ import annotations

import asyncio
import logging
import uuid

from app.config.settings import Settings
from app.execution.robinhood_accounts import (
    fetch_all_account_snapshots,
    load_all_accounts,
    resolve_account_number,
    summarize_account,
)
from app.execution.buying_power import fetch_robinhood_cash_available_usd
from app.execution.whole_share import (
    WHOLE_SHARE_QTY_ZERO,
    broker_error_text,
    is_fractional_rejection,
    open_fractional_allowed,
    whole_share_quantity,
    whole_shares_to_sell,
)
from app.parsing.option_guard import is_option_like_ticker
from app.execution.holdings import (
    BrokerHolding,
    BrokerPortfolioMetrics,
    fetch_portfolio_metrics,
    fetch_robinhood_holdings,
)
from app.execution.order_details import enrich_broker_order_result
from app.execution.robinhood_session import RobinhoodSessionManager
from app.models.schemas import BrokerOrderResult
from app.risk.market_hours import TradingSession, trading_session

try:
    from robin_stocks import robinhood as rh
except Exception:  # pragma: no cover - environment-specific
    rh = None


class RobinhoodBroker:
    """Robinhood order execution with explicit live-trading guardrails."""

    def __init__(
        self,
        settings: Settings,
        logger: logging.Logger,
        session_manager: RobinhoodSessionManager | None = None,
        account_selector: str | None = None,
    ) -> None:
        self.settings = settings
        self.logger = logger
        self._session = session_manager or RobinhoodSessionManager(settings=settings, logger=logger)
        self._account_selector = account_selector if account_selector is not None else settings.robinhood_account
        self._account_number: str | None = None

    async def buy_market(self, ticker: str, amount_usd: float) -> BrokerOrderResult:
        return await self._place_order("buy", ticker, amount_usd=amount_usd)

    async def sell_market(
        self, ticker: str, quantity: float, *, amount_usd: float | None = None
    ) -> BrokerOrderResult:
        return await self._place_order("sell", ticker, quantity=quantity, amount_usd=amount_usd)

    async def sell_limit(
        self, ticker: str, quantity: float, limit_price: float
    ) -> BrokerOrderResult:
        """Limit sell that can open a short. Does not require a long position."""
        return await self._place_limit_quantity(
            "sell", ticker, quantity=quantity, limit_price=limit_price
        )

    async def buy_quantity(
        self, ticker: str, quantity: float, limit_price: float
    ) -> BrokerOrderResult:
        """Limit buy of an exact share count, used to cover a short."""
        return await self._place_limit_quantity(
            "buy", ticker, quantity=quantity, limit_price=limit_price
        )

    async def buy_limit_at_ask(self, ticker: str, amount_usd: float) -> BrokerOrderResult:
        if is_option_like_ticker(ticker):
            return BrokerOrderResult(
                status="failed",
                simulation=not self.settings.live_trading_enabled,
                error_message="options_not_supported",
                raw_response={"error": "options_not_supported", "ticker": ticker},
            )
        if not self.settings.live_trading_enabled:
            simulated_ask = 100.0
            quantity = round(amount_usd / simulated_ask, 6)
            return enrich_broker_order_result(
                BrokerOrderResult(
                    status="simulated",
                    order_id=f"sim-{uuid.uuid4().hex[:12]}",
                    simulation=True,
                    quantity=quantity,
                    account_number=self._account_number,
                    raw_response={
                        "order_type": "limit_at_ask",
                        "ticker": ticker,
                        "amount_usd": amount_usd,
                        "ask": simulated_ask,
                        "limit_price": simulated_ask,
                    },
                ),
                order_execution_mode="limit_at_ask",
            )

        if rh is None:
            return BrokerOrderResult(
                status="failed",
                simulation=False,
                raw_response={"error": "robin_stocks_unavailable"},
            )

        login_error = await asyncio.to_thread(self._ensure_live_session)
        if login_error:
            return BrokerOrderResult(status="failed", simulation=False, raw_response={"error": login_error})

        try:
            response = await asyncio.to_thread(self._submit_limit_buy_at_ask, ticker, amount_usd)
            order_id = response.get("order_id")
            return enrich_broker_order_result(
                BrokerOrderResult(
                    status=response.get("status", "submitted"),
                    order_id=order_id,
                    simulation=False,
                    quantity=response.get("quantity"),
                    account_number=response.get("account_number"),
                    raw_response=response,
                ),
                order_execution_mode="limit_at_ask",
            )
        except ValueError as exc:
            self.logger.warning(
                "live_order_rejected",
                extra={"error": str(exc), "ticker": ticker, "amount_usd": amount_usd},
            )
            return enrich_broker_order_result(
                BrokerOrderResult(
                    status="failed",
                    simulation=False,
                    raw_response={"error": str(exc), "ticker": ticker, "order_type": "limit_at_ask"},
                ),
                order_execution_mode="limit_at_ask",
            )
        except Exception as exc:
            self.logger.exception("broker_order_failed", extra={"error": str(exc), "ticker": ticker})
            return enrich_broker_order_result(
                BrokerOrderResult(
                    status="failed",
                    simulation=False,
                    raw_response={"error": str(exc), "ticker": ticker, "order_type": "limit_at_ask"},
                ),
                order_execution_mode="limit_at_ask",
            )

    def fetch_order_info(self, order_id: str) -> dict | None:
        if rh is None or not order_id:
            return None
        if self._ensure_live_session() is not None:
            return None
        info = rh.orders.get_stock_order_info(order_id)
        if isinstance(info, list) and info:
            info = info[0]
        return info if isinstance(info, dict) else None

    def get_broker_snapshot(self) -> tuple[list[BrokerHolding], BrokerPortfolioMetrics, str | None]:
        """Fetch holdings and portfolio metrics with a single auth check."""
        if rh is None:
            empty = BrokerPortfolioMetrics(None, None, None, None, None)
            return [], empty, "robin_stocks_unavailable"
        login_error = self._ensure_live_session()
        if login_error:
            empty = BrokerPortfolioMetrics(None, None, None, None, None)
            return [], empty, login_error
        holdings = fetch_robinhood_holdings(self._account_number)[0]
        metrics = fetch_portfolio_metrics(self._account_number)
        return holdings, metrics, None

    def get_quote(self, ticker: str) -> tuple[float | None, float | None]:
        """Return (bid, ask) for a price-limit check. Missing sides are None."""
        if rh is None:
            return None, None
        if self._ensure_live_session() is not None:
            return None, None
        symbol = ticker.upper()
        bid = None
        ask = None
        try:
            quote = rh.stocks.get_stock_quote_by_symbol(symbol)
            if isinstance(quote, list) and quote:
                quote = quote[0]
            if isinstance(quote, dict):
                last = _positive_quote(
                    quote.get("last_trade_price") or quote.get("lastTradePrice")
                )
                bid = _positive_quote(quote.get("bid_price") or quote.get("bidPrice")) or last
                ask = _positive_quote(
                    quote.get("ask_price")
                    or quote.get("askPrice")
                    or quote.get("last_trade_price")
                )
        except Exception:
            bid = None
            ask = None
        if bid is None or ask is None:
            try:
                pricebook = rh.stocks.get_pricebook_by_symbol(symbol)
                if isinstance(pricebook, list) and pricebook:
                    pricebook = pricebook[0]
                if isinstance(pricebook, dict):
                    if bid is None:
                        bid = _pricebook_side(pricebook.get("bids"))
                    if ask is None:
                        ask = _pricebook_side(pricebook.get("asks"))
            except Exception:
                pass
        return bid, ask

    def get_cash_available_usd(self) -> float | None:
        if rh is None:
            return None
        login_error = self._ensure_live_session()
        if login_error:
            return None
        return fetch_robinhood_cash_available_usd(self._account_number)

    def get_holdings(self) -> tuple[list[BrokerHolding], str | None]:
        if rh is None:
            return [], "robin_stocks_unavailable"
        login_error = self._ensure_live_session()
        if login_error:
            return [], login_error
        return fetch_robinhood_holdings(self._account_number)

    def get_holding(self, ticker: str) -> tuple[BrokerHolding | None, str | None]:
        """Return the current open position for one ticker from Robinhood."""
        holdings, error = self.get_holdings()
        if error:
            return None, error
        symbol = ticker.upper()
        for row in holdings:
            if row.ticker == symbol:
                return row, None
        return None, None

    def get_portfolio_metrics(self) -> BrokerPortfolioMetrics:
        if rh is None:
            return BrokerPortfolioMetrics(None, None, None, None, None)
        login_error = self._ensure_live_session()
        if login_error:
            return BrokerPortfolioMetrics(None, None, None, None, None)
        return fetch_portfolio_metrics(self._account_number)

    async def _place_order(
        self,
        side: str,
        ticker: str,
        *,
        amount_usd: float | None = None,
        quantity: float | None = None,
    ) -> BrokerOrderResult:
        if is_option_like_ticker(ticker):
            return BrokerOrderResult(
                status="failed",
                simulation=not self.settings.live_trading_enabled,
                error_message="options_not_supported",
                raw_response={"error": "options_not_supported", "ticker": ticker},
            )
        mode = "fractional_market_quantity" if side == "sell" else "fractional_market"

        if side == "sell":
            if quantity is None or quantity <= 0:
                return enrich_broker_order_result(
                    BrokerOrderResult(
                        status="failed",
                        simulation=False,
                        raw_response={
                            "error": "missing_sell_quantity",
                            "ticker": ticker,
                            "order_type": mode,
                        },
                    ),
                    order_execution_mode=mode,
                )
        elif amount_usd is None or amount_usd <= 0:
            return enrich_broker_order_result(
                BrokerOrderResult(
                    status="failed",
                    simulation=False,
                    raw_response={
                        "error": "missing_buy_amount",
                        "ticker": ticker,
                        "order_type": mode,
                    },
                ),
                order_execution_mode=mode,
            )

        if not self.settings.live_trading_enabled:
            return enrich_broker_order_result(
                BrokerOrderResult(
                    status="simulated",
                    order_id=f"sim-{uuid.uuid4().hex[:12]}",
                    simulation=True,
                    quantity=quantity,
                    raw_response={
                        "side": side,
                        "ticker": ticker,
                        "amount_usd": amount_usd,
                        "quantity": quantity,
                        "order_type": mode,
                    },
                ),
                order_execution_mode=mode,
            )

        if rh is None:
            return BrokerOrderResult(
                status="failed",
                simulation=False,
                raw_response={"error": "robin_stocks_unavailable"},
            )

        login_error = await asyncio.to_thread(self._ensure_live_session)
        if login_error:
            return BrokerOrderResult(status="failed", simulation=False, raw_response={"error": login_error})

        try:
            if side == "sell":
                response = await asyncio.to_thread(self._submit_sell_order, ticker, quantity)
            else:
                response = await asyncio.to_thread(self._submit_buy_order, ticker, amount_usd)
            order_id = response.get("id") if isinstance(response, dict) else None
            return enrich_broker_order_result(
                BrokerOrderResult(
                    status="submitted",
                    order_id=order_id,
                    simulation=False,
                    quantity=quantity,
                    account_number=self._account_number,
                    raw_response={
                        "order_type": mode,
                        "side": side,
                        "ticker": ticker,
                        "amount_usd": amount_usd,
                        "quantity": quantity,
                        "broker_response": response if isinstance(response, dict) else {"raw": str(response)},
                    },
                ),
                order_execution_mode=mode,
            )
        except Exception as exc:
            self.logger.exception("broker_order_failed", extra={"error": str(exc), "ticker": ticker, "side": side})
            return enrich_broker_order_result(
                BrokerOrderResult(
                    status="failed",
                    simulation=False,
                    raw_response={
                        "error": str(exc),
                        "ticker": ticker,
                        "side": side,
                        "order_type": mode,
                        "quantity": quantity,
                    },
                ),
                order_execution_mode=mode,
            )

    async def _place_limit_quantity(
        self,
        side: str,
        ticker: str,
        *,
        quantity: float,
        limit_price: float,
    ) -> BrokerOrderResult:
        mode = "limit_quantity"
        if is_option_like_ticker(ticker):
            return BrokerOrderResult(
                status="failed",
                simulation=not self.settings.live_trading_enabled,
                error_message="options_not_supported",
                raw_response={"error": "options_not_supported", "ticker": ticker},
            )
        if quantity <= 0 or limit_price <= 0:
            return BrokerOrderResult(
                status="failed",
                simulation=not self.settings.live_trading_enabled,
                error_message="invalid_limit_quantity",
                raw_response={"error": "invalid_limit_quantity", "ticker": ticker},
            )
        amount_usd = round(float(quantity) * float(limit_price), 2)
        if not self.settings.live_trading_enabled:
            return enrich_broker_order_result(
                BrokerOrderResult(
                    status="simulated",
                    order_id=f"sim-{uuid.uuid4().hex[:12]}",
                    simulation=True,
                    quantity=quantity,
                    raw_response={
                        "side": side,
                        "ticker": ticker,
                        "amount_usd": amount_usd,
                        "quantity": quantity,
                        "limit_price": limit_price,
                        "order_type": mode,
                    },
                ),
                order_execution_mode=mode,
            )
        if rh is None:
            return BrokerOrderResult(
                status="failed",
                simulation=False,
                raw_response={"error": "robin_stocks_unavailable"},
            )
        login_error = await asyncio.to_thread(self._ensure_live_session)
        if login_error:
            return BrokerOrderResult(
                status="failed", simulation=False, raw_response={"error": login_error}
            )
        market_hours, extended = self._session_order_flags()
        try:
            response = await asyncio.to_thread(
                self._order_limit,
                symbol=ticker.upper(),
                quantity=float(quantity),
                side=side,
                limit_price=float(limit_price),
                market_hours=market_hours,
                extended=extended,
            )
        except Exception as exc:
            self.logger.exception(
                "broker_order_failed",
                extra={"error": str(exc), "ticker": ticker, "side": side},
            )
            return enrich_broker_order_result(
                BrokerOrderResult(
                    status="failed",
                    simulation=False,
                    raw_response={
                        "error": str(exc),
                        "ticker": ticker,
                        "side": side,
                        "order_type": mode,
                        "quantity": quantity,
                        "limit_price": limit_price,
                    },
                ),
                order_execution_mode=mode,
            )
        order_id = response.get("id") if isinstance(response, dict) else None
        return enrich_broker_order_result(
            BrokerOrderResult(
                status="submitted",
                order_id=order_id,
                simulation=False,
                quantity=quantity,
                account_number=self._account_number,
                raw_response={
                    "order_type": mode,
                    "side": side,
                    "ticker": ticker,
                    "amount_usd": amount_usd,
                    "quantity": quantity,
                    "limit_price": limit_price,
                    "broker_response": response if isinstance(response, dict) else {"raw": str(response)},
                },
            ),
            order_execution_mode=mode,
        )

    async def verify_login(self) -> dict:
        """Log in to Robinhood and fetch account profile (no order). Works outside market hours."""
        if rh is None:
            return {"ok": False, "error": "robin_stocks_unavailable"}

        if not self.settings.robinhood_username or not self.settings.robinhood_password:
            return {"ok": False, "error": "missing_robinhood_credentials"}

        login_ok = await asyncio.to_thread(self._session.ensure_session, force=True)
        if login_ok is not None:
            return {"ok": False, "error": login_ok}

        try:
            profile = await asyncio.to_thread(self._load_login_profile)
            return {"ok": True, **profile}
        except Exception as exc:
            self.logger.exception("robinhood_profile_fetch_failed", extra={"error": str(exc)})
            return {"ok": False, "error": str(exc), "logged_in": True}

    def list_accounts(self) -> list[dict]:
        if rh is None:
            return []
        if self._ensure_live_session() is not None:
            return []
        return [summarize_account(account) for account in load_all_accounts()]

    async def verify_all_accounts(self) -> dict:
        """Log in once and fetch balance snapshots for every linked brokerage account."""
        if rh is None:
            return {"ok": False, "error": "robin_stocks_unavailable"}

        if not self.settings.robinhood_username or not self.settings.robinhood_password:
            return {"ok": False, "error": "missing_robinhood_credentials"}

        login_ok = await asyncio.to_thread(self._session.ensure_session, force=True)
        if login_ok is not None:
            return {"ok": False, "error": login_ok}

        try:
            user = await asyncio.to_thread(rh.profiles.load_user_profile)
            if isinstance(user, list) and user:
                user = user[0]
            username = user.get("username") if isinstance(user, dict) else None

            accounts = await asyncio.to_thread(load_all_accounts)
            snapshots = await asyncio.to_thread(fetch_all_account_snapshots, accounts)
            all_ok = bool(snapshots) and all(row.get("ok") for row in snapshots)
            return {
                "ok": all_ok,
                "username": username,
                "account_count": len(snapshots),
                "accounts": snapshots,
                "robinhood_account_setting": self.settings.robinhood_account,
            }
        except Exception as exc:
            self.logger.exception("robinhood_verify_all_accounts_failed", extra={"error": str(exc)})
            return {"ok": False, "error": str(exc), "logged_in": True}

    def _load_login_profile(self) -> dict:
        session_error = self._ensure_live_session()
        if session_error:
            raise ValueError(session_error)

        user = rh.profiles.load_user_profile()
        if isinstance(user, list) and user:
            user = user[0]
        username = user.get("username") if isinstance(user, dict) else None

        accounts = load_all_accounts()
        selected = next(
            (summarize_account(account) for account in accounts if account.get("account_number") == self._account_number),
            None,
        )

        return {
            "username": username,
            "account_number": self._account_number,
            "robinhood_account": self._account_selector,
            "selected_account": selected,
            "available_accounts": [summarize_account(account) for account in accounts],
        }

    def _ensure_live_session(self) -> str | None:
        login_error = self._session.ensure_session()
        if login_error:
            return login_error
        try:
            self._account_number = resolve_account_number(
                self._account_selector,
                load_all_accounts(),
            )
        except ValueError as exc:
            return str(exc)
        return None

    def session_snapshot(self):
        return self._session.snapshot()

    def _submit_limit_buy_at_ask(self, ticker: str, amount_usd: float) -> dict:
        symbol = ticker.upper()
        ask = self._fetch_ask_price(symbol)
        if ask <= 0:
            raise ValueError(f"invalid_ask_price:{symbol}")

        quantity = round(amount_usd / ask, 6)
        market_hours, extended = self._session_order_flags()
        limit_price = float(rh.stocks.round_price(ask))
        # Size whole shares off the limit we will actually pay, so notional
        # stays within the cash-capped dollar amount.
        whole = whole_share_quantity(amount_usd, limit_price)
        # Extended + 24H sessions are whole-share only on Robinhood.
        if market_hours != TradingSession.REGULAR.value or self._open_fractional_allowed(symbol) is False:
            quantity = float(whole)
        if quantity <= 0:
            raise ValueError(WHOLE_SHARE_QTY_ZERO)

        # order_buy_limit omits market_hours (defaults to regular_hours) which
        # mismatches extendedHours=true — call order() with an explicit session.
        # VICR on 2026-12-03 12:54 ET failed because extendedHours was always
        # true during regular hours. Flags must be a matched pair.
        response = self._order_limit(
            symbol=symbol,
            quantity=quantity,
            side="buy",
            limit_price=limit_price,
            market_hours=market_hours,
            extended=extended,
        )
        error = broker_error_text(response)
        if error and is_fractional_rejection(error) and quantity != float(whole):
            if whole < 1:
                raise ValueError(WHOLE_SHARE_QTY_ZERO)
            quantity = float(whole)
            response = self._order_limit(
                symbol=symbol,
                quantity=quantity,
                side="buy",
                limit_price=limit_price,
                market_hours=market_hours,
                extended=extended,
            )

        order_id = None
        if isinstance(response, dict):
            order_id = response.get("id")
        elif isinstance(response, list) and response and isinstance(response[0], dict):
            order_id = response[0].get("id")
            response = response[0]

        payload = {
            "status": "submitted",
            "order_id": order_id,
            "order_type": "limit_at_ask",
            "ticker": symbol,
            "amount_usd": amount_usd,
            "ask": ask,
            "limit_price": limit_price,
            "quantity": quantity,
            "account_number": self._account_number,
            "broker_response": response,
        }
        self.logger.info(
            "live_order_submitted",
            extra={
                "event_type": "live_order",
                "ticker": symbol,
                "ask": ask,
                "limit_price": limit_price,
                "quantity": quantity,
                "order_id": order_id,
                "amount_usd": amount_usd,
                "account_number": self._account_number,
            },
        )
        return payload

    @staticmethod
    def _fetch_ask_price(symbol: str) -> float:
        quote = rh.stocks.get_stock_quote_by_symbol(symbol)
        if isinstance(quote, list) and quote:
            quote = quote[0]
        if isinstance(quote, dict):
            for key in ("ask_price", "askPrice", "last_trade_price", "last_extended_hours_trade_price"):
                raw = quote.get(key)
                if raw is not None:
                    return float(raw)

        pricebook = rh.stocks.get_pricebook_by_symbol(symbol)
        if isinstance(pricebook, list) and pricebook:
            pricebook = pricebook[0]
        if isinstance(pricebook, dict):
            asks = pricebook.get("asks")
            if isinstance(asks, list) and asks:
                top = asks[0]
                if isinstance(top, dict) and top.get("price") is not None:
                    return float(top["price"])

        latest = rh.stocks.get_latest_price(symbol, includeExtendedHours=False)
        if isinstance(latest, list) and latest:
            return float(latest[0])
        if isinstance(latest, str):
            return float(latest)

        raise ValueError(f"ask_price_unavailable:{symbol}")

    def _submit_buy_order(self, ticker: str, amount_usd: float) -> dict:
        # Dollar buys are fractional. If the name cannot open a fractional
        # position, place one whole-share order instead (same cash cap).
        symbol = ticker.upper()
        market_hours, extended = self._session_order_flags()
        if self._open_fractional_allowed(symbol) is False or market_hours != TradingSession.REGULAR.value:
            return self._submit_limit_buy_at_ask(symbol, amount_usd)
        response = rh.orders.order_buy_fractional_by_price(
            symbol=symbol,
            amountInDollars=amount_usd,
            account_number=self._account_number,
            timeInForce=self._time_in_force(quantity=0.5),
            extendedHours=extended,
            market_hours=market_hours,
        )
        if not isinstance(response, dict):
            response = {"response": response}
        error = broker_error_text(response)
        if error and is_fractional_rejection(error):
            return self._submit_limit_buy_at_ask(symbol, amount_usd)
        return response

    def _submit_sell_order(self, ticker: str, quantity: float) -> dict:
        market_hours, extended = self._session_order_flags()
        qty = float(quantity)
        held = qty
        whole = whole_shares_to_sell(qty, held=held)
        fractional_ok = self._open_fractional_allowed(ticker.upper())
        if market_hours != TradingSession.REGULAR.value or fractional_ok is False:
            if whole < 1:
                raise ValueError(WHOLE_SHARE_QTY_ZERO)
            qty = float(whole)
        elif qty <= 0:
            raise ValueError("below_minimum_notional")
        response = self._sell_quantity(ticker, qty, market_hours=market_hours, extended=extended)
        error = broker_error_text(response)
        if error and is_fractional_rejection(error) and qty != float(whole):
            if whole < 1:
                raise ValueError(WHOLE_SHARE_QTY_ZERO)
            response = self._sell_quantity(
                ticker, float(whole), market_hours=market_hours, extended=extended
            )
        return response

    def _order_limit(
        self,
        *,
        symbol: str,
        quantity: float,
        side: str,
        limit_price: float,
        market_hours: str,
        extended: bool,
    ) -> dict:
        try:
            response = rh.orders.order(
                symbol=symbol,
                quantity=quantity,
                side=side,
                limitPrice=limit_price,
                account_number=self._account_number,
                timeInForce=self._time_in_force(quantity=quantity),
                extendedHours=extended,
                market_hours=market_hours,
            )
        except Exception as exc:
            if is_fractional_rejection(str(exc)):
                return {"detail": str(exc)}
            raise
        if isinstance(response, dict):
            return response
        return {"response": response}

    def _sell_quantity(self, ticker: str, qty: float, *, market_hours: str, extended: bool) -> dict:
        try:
            response = rh.orders.order_sell_fractional_by_quantity(
                symbol=ticker,
                quantity=qty,
                account_number=self._account_number,
                timeInForce=self._time_in_force(quantity=qty),
                extendedHours=extended,
                market_hours=market_hours,
            )
        except Exception as exc:
            if is_fractional_rejection(str(exc)):
                return {"detail": str(exc)}
            raise
        if isinstance(response, dict):
            return response
        return {"response": response}

    def _open_fractional_allowed(self, symbol: str) -> bool | None:
        stocks = getattr(rh, "stocks", None)
        getter = getattr(stocks, "get_instruments_by_symbols", None)
        if not callable(getter):
            return None
        try:
            rows = getter(symbol)
        except Exception:
            return None
        if isinstance(rows, list) and rows:
            instrument = rows[0]
        elif isinstance(rows, dict):
            instrument = rows
        else:
            return None
        return open_fractional_allowed(instrument)

    async def sell_stop_loss(
        self,
        ticker: str,
        quantity: float,
        stop_price: float,
    ) -> BrokerOrderResult:
        """Place a native Robinhood sell stop-loss (GTC)."""
        if not self.settings.live_trading_enabled or not getattr(
            self.settings, "enable_live_stop_orders", False
        ):
            return enrich_broker_order_result(
                BrokerOrderResult(
                    status="simulated",
                    order_id=f"sim-stop-{uuid.uuid4().hex[:12]}",
                    simulation=True,
                    quantity=quantity,
                    order_type="stop_loss",
                    limit_price=stop_price,
                    account_number=self._account_number,
                    raw_response={
                        "order_type": "stop_loss",
                        "ticker": ticker,
                        "quantity": quantity,
                        "stop_price": stop_price,
                    },
                ),
                order_execution_mode="stop_loss",
            )

        if rh is None:
            return BrokerOrderResult(
                status="failed",
                simulation=False,
                error_message="robin_stocks_unavailable",
            )

        login_error = await asyncio.to_thread(self._ensure_live_session)
        if login_error:
            return BrokerOrderResult(
                status="failed",
                simulation=False,
                error_message=login_error,
            )

        try:
            response = await asyncio.to_thread(
                rh.orders.order_sell_stop_loss,
                symbol=ticker.upper(),
                quantity=quantity,
                stopPrice=rh.stocks.round_price(stop_price),
                account_number=self._account_number,
                timeInForce=self._time_in_force(quantity=quantity),
                extendedHours=self._extended_hours(),
            )
        except Exception as exc:  # pragma: no cover - broker/network
            return BrokerOrderResult(
                status="failed",
                simulation=False,
                error_message=str(exc)[:200],
            )

        order_id = None
        if isinstance(response, dict):
            order_id = response.get("id")
        elif isinstance(response, list) and response and isinstance(response[0], dict):
            order_id = response[0].get("id")
            response = response[0]

        return enrich_broker_order_result(
            BrokerOrderResult(
                status="submitted",
                order_id=order_id,
                simulation=False,
                quantity=quantity,
                order_type="stop_loss",
                limit_price=stop_price,
                account_number=self._account_number,
                raw_response=response if isinstance(response, dict) else {"response": response},
            ),
            order_execution_mode="stop_loss",
        )

    async def cancel_order(self, order_id: str) -> bool:
        if not order_id or rh is None:
            return False
        if order_id.startswith("sim-"):
            return True
        try:
            await asyncio.to_thread(rh.orders.cancel_stock_order, order_id)
            return True
        except Exception:
            return False

    def _time_in_force(self, *, quantity: float | None = None) -> str:
        """Return Robinhood time-in-force.

        Fractional equity orders are rejected with
        ``Invalid time in force for fractional order`` when sent as GTC, so any
        non-whole quantity forces ``gfd`` regardless of the configured default.
        """
        value = str(getattr(self.settings, "order_time_in_force", "gtc") or "gtc").lower()
        if value not in {"gtc", "gfd"}:
            value = "gtc"
        if quantity is not None and not float(quantity).is_integer():
            return "gfd"
        return value

    def _session_order_flags(self) -> tuple[str, bool]:
        """Return ``(market_hours, extended_hours)`` matched for Robinhood.

        Robinhood rejects mismatched pairs (e.g. extendedHours=true with
        market_hours=regular_hours). Outside the 23/5 week we still fall back
        to regular_hours / false so queued releases at the open stay valid.
        """
        if not bool(getattr(self.settings, "order_extended_hours", True)):
            return TradingSession.REGULAR.value, False
        session = trading_session()
        if session == TradingSession.CLOSED:
            # Caller should have deferred; keep a safe regular-hours payload.
            return TradingSession.REGULAR.value, False
        return session.value, session != TradingSession.REGULAR

    def _extended_hours(self) -> bool:
        """Whether to submit with Robinhood extendedHours=true."""
        return self._session_order_flags()[1]


def _positive_quote(value: object) -> float | None:
    try:
        price = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return price if price > 0 else None


def _pricebook_side(levels: object) -> float | None:
    if not isinstance(levels, list) or not levels:
        return None
    top = levels[0]
    if isinstance(top, dict):
        return _positive_quote(top.get("price"))
    return None
