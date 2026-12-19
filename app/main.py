from __future__ import annotations

from contextlib import asynccontextmanager
import asyncio
import inspect

from fastapi import FastAPI

from app.api.routes import create_router
from app.config.account_managers import default_manager_id, parse_bot_managers
from app.config.settings import get_settings
from app.db.init_db import init_db
from app.db.manager_repair import repair_manager_ids
from app.db.session import SessionLocal
from app.execution.mock_broker import MockBroker
from app.execution.robinhood_broker import RobinhoodBroker
from app.execution.robinhood_session import RobinhoodSessionManager
from app.parsing.factory import build_signal_parser
from app.risk.risk_manager import RiskConfig, RiskManager
from app.risk.selective_follow import SelectiveFollowConfig
from app.runtime import build_ingestion_service, build_logger, build_twitter_client
from app.services.account_manager import AccountManager
from app.services.alerts import AlertService
from app.services.grokbot_webhook import GrokbotWebhook
from app.services.audit import ExecutionAuditLogger
from app.services.daily_digest import DailyDigestService
from app.services.heartbeat import HeartbeatPinger
from app.services.watchlist import WatchlistRegistry
from app.portfolio.quotes import QuoteProvider
from app.services.pnl_service import PnlService
from app.services.trade_status import TradeStatusSync
from app.services.worker import BotOrchestrator

settings = get_settings()
logger = build_logger(settings)

init_db()

alert_service = AlertService(
    webhook_url=settings.alert_webhook_url,
    enabled=settings.alert_enabled,
    on_live_trades=settings.alert_on_live_trades,
    on_rejected_signals=settings.alert_on_rejected_signals,
    rejected_reasons=settings.alert_rejected_reasons,
    on_worker_errors=settings.alert_on_worker_errors,
    cooldown_seconds=settings.alert_cooldown_seconds,
    dashboard_url=settings.alert_dashboard_url,
    logger=logger,
)
grokbot_webhook = GrokbotWebhook(
    url=settings.grokbot_webhook_url,
    secret=settings.grokbot_webhook_secret,
    logger=logger,
    timeout_seconds=settings.grokbot_webhook_timeout_seconds,
    retries=settings.grokbot_webhook_retries,
)
digest_service = DailyDigestService(SessionLocal)

twitter_client = build_twitter_client(settings, logger)
ingestion_service = build_ingestion_service(
    settings=settings,
    twitter_client=twitter_client,
    session_factory=SessionLocal,
    logger=logger,
)
if hasattr(ingestion_service, "alert_service"):
    ingestion_service.alert_service = alert_service
if hasattr(ingestion_service, "grokbot_webhook"):
    ingestion_service.grokbot_webhook = grokbot_webhook

parser = build_signal_parser(settings)
audit_logger = ExecutionAuditLogger(session_factory=SessionLocal, logger=logger)

risk_config = RiskConfig(
    default_buy_allocation_pct=settings.default_buy_allocation_pct,
    standard_buy_allocation_pct_max=settings.standard_buy_allocation_pct_max,
    reload_buy_allocation_pct_max=settings.reload_buy_allocation_pct_max,
    thesis_buy_allocation_pct_min=settings.thesis_buy_allocation_pct_min,
    thesis_buy_allocation_pct_max=settings.thesis_buy_allocation_pct_max,
    min_trade_notional_pct=settings.min_trade_notional_pct,
    min_trade_notional_usd=settings.min_trade_notional_usd,
    cash_buffer_pct=settings.cash_buffer_pct,
    max_sell_notional_pct=settings.max_sell_notional_pct,
    ck_portfolio_usd=settings.resolved_ck_portfolio_usd,
    cooldown_seconds=settings.cooldown_seconds,
    duplicate_window_seconds=settings.duplicate_window_seconds,
    trading_window_enabled=settings.trading_window_enabled,
    order_extended_hours=settings.order_extended_hours,
    us_symbols_only=settings.us_symbols_only,
    max_trades_per_ticker_per_day=settings.max_trades_per_ticker_per_day,
    daily_limit_counts_simulation=settings.daily_limit_counts_simulation,
    live_trading_enabled=settings.live_trading_enabled,
    min_sell_notional_usd=settings.min_sell_notional_usd,
    watchlist_stale_days=settings.watchlist_stale_days,
    watchlist_max_conviction_score=settings.watchlist_max_conviction_score,
    selective_follow=SelectiveFollowConfig(
        enabled=settings.selective_follow_enabled,
        min_buy_alloc_pct=settings.selective_follow_min_buy_alloc_pct,
        max_buy_entry_price=settings.selective_follow_max_buy_entry_price,
        min_buy_entry_price=settings.selective_follow_min_buy_entry_price,
        short_round_up_max_entry_price=settings.selective_follow_short_round_up_max_entry_price,
        short_round_up_max_extra_usd=settings.selective_follow_short_round_up_max_extra_usd,
    ),
)

watchlist_registry = WatchlistRegistry(
    max_conviction_score=settings.watchlist_max_conviction_score,
    stale_days=settings.watchlist_stale_days,
)

manager_configs = parse_bot_managers(settings)
rh_session: RobinhoodSessionManager | None = None
account_managers: list[AccountManager] = []
brokers_by_manager: dict[str, RobinhoodBroker | MockBroker] = {}
trade_status_by_manager: dict[str, TradeStatusSync] = {}

if settings.broker_backend == "mock":
    for cfg in manager_configs:
        broker = MockBroker()
        brokers_by_manager[cfg.id] = broker
        account_managers.append(
            AccountManager(
                config=cfg,
                settings=settings,
                broker=broker,
                risk_manager=RiskManager(risk_config, watchlist=watchlist_registry),
                session_factory=SessionLocal,
                logger=logger,
                trade_status_sync=None,
                alert_service=alert_service,
                grokbot_webhook=grokbot_webhook,
            )
        )
else:
    rh_session = RobinhoodSessionManager(
        settings=settings,
        logger=logger,
        alert_service=alert_service,
        grokbot_webhook=grokbot_webhook,
    )
    for cfg in manager_configs:
        broker = RobinhoodBroker(
            settings=settings,
            logger=logger,
            session_manager=rh_session,
            account_selector=cfg.robinhood_account,
        )
        brokers_by_manager[cfg.id] = broker
        trade_status = TradeStatusSync(broker=broker, logger=logger)
        trade_status_by_manager[cfg.id] = trade_status
        account_managers.append(
            AccountManager(
                config=cfg,
                settings=settings,
                broker=broker,
                risk_manager=RiskManager(risk_config, watchlist=watchlist_registry),
                session_factory=SessionLocal,
                logger=logger,
                trade_status_sync=trade_status,
                alert_service=alert_service,
                grokbot_webhook=grokbot_webhook,
            )
        )

quote_provider = QuoteProvider(
    settings=settings,
    logger=logger,
    session_manager=rh_session,
)
pnl_service = PnlService(
    session_factory=SessionLocal,
    quote_provider=quote_provider,
    include_simulation=settings.pnl_include_simulation,
    quote_cache_seconds=settings.pnl_quote_cache_seconds,
)

orchestrator = BotOrchestrator(
    settings=settings,
    ingestion_service=ingestion_service,
    parser=parser,
    managers=account_managers,
    session_factory=SessionLocal,
    audit_logger=audit_logger,
    logger=logger,
    alert_service=alert_service,
    grokbot_webhook=grokbot_webhook,
    digest_service=digest_service,
    heartbeat=HeartbeatPinger(
        url=settings.heartbeat_ping_url,
        interval_seconds=settings.heartbeat_interval_seconds,
        logger=logger,
    ),
)


@asynccontextmanager
async def lifespan(_: FastAPI):
    if settings.broker_backend == "robinhood":
        from app.execution.robinhood_auth_age import pickle_path

        manager_to_account: dict[str, str] = {}
        for cfg in manager_configs:
            broker = brokers_by_manager.get(cfg.id)
            if isinstance(broker, RobinhoodBroker):
                # No usable OAuth session → skip blocking device-approval during
                # boot. Placeholder pickles only keep device_token for manual
                # reauth (dashboard Refresh RH auth).
                from app.execution.robinhood_token_refresh import (
                    is_placeholder_session,
                    load_pickle_session,
                    promote_pickle_to_last_good,
                    recover_pickle_from_last_good,
                )

                # Mid-reauth crash can leave a device-token placeholder. Recover
                # last_good OAuth tokens first (no password / device approval).
                session_data = load_pickle_session()
                if session_data is None or is_placeholder_session(session_data):
                    if recover_pickle_from_last_good():
                        session_data = load_pickle_session()
                if session_data is None or is_placeholder_session(session_data):
                    logger.warning(
                        "robinhood_startup_skip_no_usable_session",
                        extra={
                            "event_type": "robinhood_auth",
                            "placeholder": bool(
                                session_data and is_placeholder_session(session_data)
                            ),
                        },
                    )
                    continue
                # Seed durable last_good so future placeholder crashes can recover.
                promote_pickle_to_last_good()
                # Bound startup so a rate-limited device-approval poll cannot
                # hold /health offline for the full reauth timeout.
                try:
                    login_error = await asyncio.wait_for(
                        asyncio.to_thread(broker._ensure_live_session),
                        timeout=45,
                    )
                except TimeoutError:
                    login_error = "robinhood_startup_login_timeout"
                    logger.warning(
                        "robinhood_startup_login_timeout",
                        extra={"event_type": "robinhood_auth", "timeout_seconds": 45},
                    )
                if login_error is None and broker._account_number:
                    manager_to_account[cfg.id] = broker._account_number
        if manager_to_account:
            repaired = await asyncio.to_thread(
                repair_manager_ids,
                SessionLocal,
                manager_to_account=manager_to_account,
                legacy_manager=default_manager_id(settings, manager_configs),
            )
            if repaired:
                logger.info(
                    "manager_ids_repaired",
                    extra={"event_type": "startup", "rows_updated": repaired},
                )

    orchestrator.start()
    await alert_service.send(
        "bot_started",
        {"text": "Bot process started (PC boot, restart, or manual start)."},
        key="bot_started",
    )
    grokbot_webhook.emit(
        "bot_started",
        {"text": "Bot process started (PC boot, restart, or manual start)."},
        dedupe_key="bot_started",
    )
    yield
    await orchestrator.stop()
    close_method = getattr(twitter_client, "close", None)
    if callable(close_method):
        close_result = close_method()
        if inspect.isawaitable(close_result):
            await close_result


app = FastAPI(title=settings.app_name, lifespan=lifespan)
app.include_router(
    create_router(
        session_factory=SessionLocal,
        orchestrator=orchestrator,
        settings=settings,
        manager_configs=manager_configs,
        trade_status_by_manager=trade_status_by_manager,
        pnl_service=pnl_service,
        brokers_by_manager=brokers_by_manager,
        rh_session=rh_session,
        digest_service=digest_service,
    )
)
