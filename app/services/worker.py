from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Callable
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config.settings import Settings
from app.execution.robinhood_auth_age import (
    clear_session_alert,
    compute_auth_age,
    mark_auth_alert_sent,
    mark_session_alert_sent,
    should_alert_auth_status,
    should_alert_session_status,
)
from app.execution.robinhood_broker import RobinhoodBroker
from app.ingestion.backfill_lock import backfill_in_progress
from app.ingestion.host_chrome import quit_bot_chrome, start_bot_chrome
from app.ingestion.service import TweetIngestionService
from app.models.db_models import SignalAction, Tweet
from app.models.schemas import ManagerStateSnapshot, OrchestratorStateSnapshot
from app.parsing.factory import SignalParser
from app.risk.market_hours import (
    DIGEST_CHECKPOINTS,
    digest_date_et,
    idle_sleep_seconds,
    should_poll_x_feed,
    to_eastern,
)
from app.services.account_manager import AccountManager
from app.services.alerts import AlertService
from app.services.grokbot_webhook import GrokbotWebhook
from app.services.uncertain_tweets import build_bot_parse, holds_for_supervisor, is_uncertain_signal
from app.services.audit import ExecutionAuditLogger
from app.services.daily_digest import DailyDigestService
from app.services.heartbeat import HeartbeatPinger
from app.services.portfolio_snapshot import maybe_record_snapshot


class BotOrchestrator:
    """Polls tweets once and fans out execution to account managers."""

    def __init__(
        self,
        settings: Settings,
        ingestion_service: TweetIngestionService,
        parser: SignalParser,
        managers: list[AccountManager],
        session_factory: Callable[[], Session],
        audit_logger: ExecutionAuditLogger,
        logger: logging.Logger,
        alert_service: AlertService | None = None,
        grokbot_webhook: GrokbotWebhook | None = None,
        digest_service: DailyDigestService | None = None,
        heartbeat: HeartbeatPinger | None = None,
    ) -> None:
        self.settings = settings
        self.ingestion_service = ingestion_service
        self.parser = parser
        self.managers = managers
        self.session_factory = session_factory
        self.audit_logger = audit_logger
        self.logger = logger
        self.alert_service = alert_service
        self.grokbot_webhook = grokbot_webhook
        self.digest_service = digest_service or DailyDigestService(session_factory)
        self.heartbeat = heartbeat

        self._task: asyncio.Task[None] | None = None
        self._running = False
        self._paused = False
        self._iteration_count = 0
        self._last_error: str | None = None
        self._last_snapshot_at = 0.0
        self._last_digest_rebuild_at = 0.0
        self._last_rh_refresh_check_at = 0.0
        self._feed_idle: bool | None = None
        self._host_chrome_stopped = False
        self._last_trade_reconcile_at = 0.0

    def start(self) -> None:
        if self._task and not self._task.done():
            return
        self._running = True
        self._task = asyncio.create_task(self._run_loop(), name="bot-orchestrator")
        self.logger.debug("orchestrator_started", extra={"event_type": "worker"})

    async def stop(self) -> None:
        self._running = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        self.logger.debug("orchestrator_stopped", extra={"event_type": "worker"})

    def pause(self, manager_id: str | None = None) -> None:
        if manager_id is None:
            self._paused = True
            for manager in self.managers:
                manager.pause()
            self.logger.debug("orchestrator_paused_all", extra={"event_type": "worker"})
            return
        manager = self.get_manager(manager_id)
        if manager is not None:
            manager.pause()
            self.logger.debug("manager_paused", extra={"event_type": "worker", "manager_id": manager_id})

    def resume(self, manager_id: str | None = None) -> None:
        if manager_id is None:
            self._paused = False
            for manager in self.managers:
                manager.resume()
            self.logger.debug("orchestrator_resumed_all", extra={"event_type": "worker"})
            return
        manager = self.get_manager(manager_id)
        if manager is not None:
            manager.resume()
            self.logger.debug("manager_resumed", extra={"event_type": "worker", "manager_id": manager_id})

    def get_manager(self, manager_id: str) -> AccountManager | None:
        for manager in self.managers:
            if manager.id == manager_id:
                return manager
        return None

    def snapshot(self) -> OrchestratorStateSnapshot:
        any_paused = self._paused or any(manager.paused for manager in self.managers)
        return OrchestratorStateSnapshot(
            running=self._running,
            paused=any_paused,
            iteration_count=self._iteration_count,
            last_error=self._last_error,
            managers=[
                ManagerStateSnapshot(
                    manager_id=manager.id,
                    account_number=manager.account_number,
                    paused=manager.paused or self._paused,
                    enabled=manager.config.enabled,
                )
                for manager in self.managers
            ],
        )

    def _should_poll_feed(self) -> bool:
        return should_poll_x_feed(
            trading_window_enabled=self.settings.trading_window_enabled,
            poll_only_during_market_hours=self.settings.poll_only_during_market_hours,
        )

    async def _run_loop(self) -> None:
        while self._running:
            if self._paused or not self._should_poll_feed():
                await self._idle_once()
                continue

            if self._feed_idle is not False:
                self._host_chrome_stopped = False
                await self._start_host_chrome()
                self.logger.info(
                    "x_feed_active",
                    extra={"event_type": "x_profile", "reason": "market_hours"},
                )
                self._feed_idle = False

            try:
                # Release deferred open-queue / EH retries before new tweets so a
                # same-ticker alert cannot place first and knock out the queue
                # via daily_limit.
                await self._release_deferred_orders()
                had_activity = await self._process_iteration()
                self._iteration_count += 1
                self._last_error = None
                if self.grokbot_webhook is not None:
                    self.grokbot_webhook.clear_prefix("worker_error")
                await self._run_maintenance(had_activity=had_activity)
                # Only report healthy when tweets are actually being fetched.
                # A parked overnight feed still heartbeats from _idle_once.
                if getattr(self.ingestion_service, "consecutive_failures", 0) == 0:
                    await self._beat()
            except Exception as exc:
                self._last_error = str(exc)
                self.logger.exception("orchestrator_iteration_failed", extra={"error": str(exc)})
                self.audit_logger.write(
                    "ERROR",
                    "worker_error",
                    "orchestrator_iteration_failed",
                    {"error": str(exc)},
                )
                if self.alert_service and self.alert_service.on_worker_errors:
                    await self.alert_service.send(
                        "worker_error",
                        {"error": str(exc)},
                        key="orchestrator_iteration_failed",
                    )
                self._supervisor_emit(
                    "worker_error",
                    {"error": str(exc)},
                    dedupe_key="worker_error:orchestrator_iteration_failed",
                )

            await asyncio.sleep(self.settings.poll_interval_seconds)

    async def _idle_once(self) -> None:
        """Stay up for heartbeats and the digest, without loading X."""
        reason = "paused" if self._paused else "outside_market_hours"
        if self._feed_idle is not True:
            self.logger.info("x_feed_idle", extra={"event_type": "x_profile", "reason": reason})
            self._feed_idle = True
        if backfill_in_progress(self.settings):
            # The 7 AM backfill starts Chrome under the lock. Quit again once it drops.
            self._host_chrome_stopped = False
        elif self._paused and self._should_poll_feed():
            await self._park_feed()
        elif not self._host_chrome_stopped:
            self._host_chrome_stopped = await self._quit_host_chrome()
        await self._run_maintenance(had_activity=False)
        await self._beat()
        await asyncio.sleep(
            idle_sleep_seconds(
                poll_interval_seconds=self.settings.poll_interval_seconds,
                feed_should_poll=False,
            )
        )

    async def _start_host_chrome(self) -> None:
        if not (self.settings.playwright_cdp_url or "").strip():
            return
        try:
            await asyncio.to_thread(start_bot_chrome, self.settings)
        except Exception as exc:
            self.logger.warning(
                "host_chrome_start_failed",
                extra={"event_type": "x_profile", "error": str(exc)},
            )

    async def _quit_host_chrome(self) -> bool:
        """Quit Windows Chrome after the session. Returns True when the process is gone."""
        if not (self.settings.playwright_cdp_url or "").strip():
            return False
        shutdown = getattr(self.ingestion_service.twitter_client, "shutdown_attached_browser", None)
        if shutdown is not None:
            try:
                await shutdown()
            except Exception as exc:
                self.logger.warning(
                    "host_chrome_disconnect_failed",
                    extra={"event_type": "x_profile", "error": str(exc)},
                )
        try:
            stopped = await asyncio.to_thread(quit_bot_chrome, self.settings)
        except Exception as exc:
            self.logger.warning(
                "host_chrome_quit_failed",
                extra={"event_type": "x_profile", "error": str(exc)},
            )
            return False
        if stopped:
            self.logger.info("host_chrome_stopped", extra={"event_type": "x_profile"})
        return stopped

    async def _park_feed(self) -> None:
        park = getattr(self.ingestion_service.twitter_client, "park", None)
        if park is None:
            return
        try:
            await park()
        except Exception as exc:
            self.logger.warning(
                "x_feed_park_failed",
                extra={"event_type": "x_profile", "error": str(exc)},
            )

    async def _beat(self) -> None:
        if self.heartbeat is None:
            return
        try:
            await self.heartbeat.beat()
        except Exception as exc:
            self.logger.warning(
                "heartbeat_failed",
                extra={"event_type": "heartbeat", "error": str(exc)},
            )

    async def _process_iteration(self) -> bool:
        new_tweets = await self.ingestion_service.poll()
        if not new_tweets:
            return False

        manager_ids = [manager.id for manager in self.managers if manager.config.enabled]
        with self.session_factory() as db:
            registry = self.managers[0].risk_manager.registry if self.managers else None
            watchlist = self.managers[0].risk_manager.watchlist if self.managers else None
            known_tickers: set[str] = set()
            if registry is not None:
                known_tickers |= registry.union_tickers(db, manager_ids)
            if watchlist is not None:
                known_tickers |= watchlist.union_tickers(db, manager_ids)
            if watchlist is not None and manager_ids:
                pruned = watchlist.prune_stale(db, manager_ids)
                if pruned:
                    self.logger.info(
                        "watchlist_pruned_stale",
                        extra={"event_type": "watchlist", "removed": pruned},
                    )

        for tweet in new_tweets:
            from app.parsing.performance_recap import is_performance_recap
            from app.parsing.portfolio_image import is_portfolio_update
            from app.parsing.tweet_text import tweet_text_is_truncated

            if tweet.text_truncated or tweet_text_is_truncated(tweet.text):
                await self._hold_tweet_for_review(tweet, known_tickers, "tweet_truncated")
                continue
            if is_performance_recap(tweet.text):
                self.logger.info(
                    "performance_recap_not_traded",
                    extra={"event_type": "tweet_guard", "tweet_id": tweet.tweet_id},
                )
                continue
            if is_portfolio_update(tweet.text):
                await self._review_portfolio_update(tweet)
                continue

            signals = self.parser.parse(
                tweet.text,
                source_tweet_id=tweet.tweet_id,
                extra_known_tickers=known_tickers,
            )
            # Sells first so trims fund same-tweet buys (multi-leg rotations).
            ordered = sorted(
                signals,
                key=lambda s: (
                    0
                    if s.action == SignalAction.SELL
                    else 1
                    if s.action == SignalAction.STOP_LOSS
                    else 2
                    if s.action == SignalAction.BUY
                    else 3
                    if s.action == SignalAction.STOPPED_OUT
                    else 4
                    if s.action == SignalAction.WATCH
                    else 5
                ),
            )
            self._notify_uncertain_tweet(tweet, ordered)
            for signal in ordered:
                if signal.action == SignalAction.IGNORE:
                    continue

                if holds_for_supervisor(signal):
                    for manager in self.managers:
                        if not manager.config.enabled:
                            continue
                        await manager.record_held_signal(signal, tweet)
                    continue

                if signal.action == SignalAction.WATCH:
                    for manager in self.managers:
                        if not manager.config.enabled:
                            continue
                        await manager.record_watch(signal, tweet)
                    continue

                for manager in self.managers:
                    if not manager.config.enabled:
                        continue
                    await manager.evaluate_and_execute(signal, tweet)
        return True

    async def _run_maintenance(self, *, had_activity: bool) -> None:
        now_mono = time.monotonic()

        await self._maybe_refresh_robinhood_session(now_mono)
        await self._maybe_alert_robinhood_session()
        await self._maybe_alert_robinhood_auth_age()
        await self._release_deferred_orders()
        await self._maybe_reconcile_trades(now_mono)

        if self.settings.snapshot_enabled:
            interval = max(60, self.settings.snapshot_interval_seconds)
            if now_mono - self._last_snapshot_at >= interval:
                for manager in self.managers:
                    if not manager.config.enabled:
                        continue
                    if not isinstance(manager.broker, RobinhoodBroker):
                        continue
                    try:
                        await asyncio.to_thread(
                            maybe_record_snapshot,
                            broker=manager.broker,
                            settings=self.settings,
                            session_factory=self.session_factory,
                            logger=self.logger,
                        )
                    except Exception as exc:
                        self.logger.warning(
                            "snapshot_maintenance_failed",
                            extra={"event_type": "snapshot", "error": str(exc)},
                        )
                self._last_snapshot_at = now_mono

        if not self.settings.daily_digest_enabled:
            return

        rebuild_interval = max(60, self.settings.daily_digest_rebuild_interval_seconds)
        should_rebuild = had_activity and self.settings.daily_digest_live_update
        if now_mono - self._last_digest_rebuild_at >= rebuild_interval:
            should_rebuild = True
        if should_rebuild:
            try:
                await asyncio.to_thread(self.digest_service.rebuild)
                self._last_digest_rebuild_at = now_mono
            except Exception as exc:
                self.logger.warning(
                    "digest_rebuild_failed",
                    extra={"event_type": "digest", "error": str(exc)},
                )

        await self._maybe_digest_checkpoints()

    async def _release_deferred_orders(self) -> None:
        # Always call release: it handles open-queue (defer) and EH retries separately.
        if not (
            self.settings.defer_outside_market_hours or self.settings.order_extended_hours
        ):
            return
        for manager in self.managers:
            if not manager.config.enabled:
                continue
            try:
                released = await manager.release_queued_signals()
            except Exception as exc:
                self.logger.warning(
                    "deferred_order_release_failed",
                    extra={
                        "event_type": "signal_queued",
                        "manager_id": manager.id,
                        "error": str(exc),
                    },
                )
                continue
            if released:
                self.logger.info(
                    "deferred_orders_processed",
                    extra={
                        "event_type": "signal_queued",
                        "manager_id": manager.id,
                        "handled": released,
                    },
                )

    def _robinhood_session_manager(self):
        for manager in self.managers:
            broker = getattr(manager, "broker", None)
            if isinstance(broker, RobinhoodBroker):
                return broker._session
        return None

    async def _maybe_refresh_robinhood_session(self, now_mono: float) -> None:
        """Silent OAuth restore/refresh only — never password + device approval."""
        if self.settings.broker_backend != "robinhood":
            return
        interval = max(60, int(self.settings.robinhood_refresh_check_seconds))
        if now_mono - self._last_rh_refresh_check_at < interval:
            return
        self._last_rh_refresh_check_at = now_mono

        session = self._robinhood_session_manager()
        if session is None:
            return

        snap = session.snapshot()
        age = compute_auth_age(
            max_age_days=self.settings.robinhood_pickle_max_age_days,
            warn_days=self.settings.robinhood_pickle_warn_days,
        )
        refresh_lead = max(0.0, float(self.settings.robinhood_refresh_before_expiry_days))
        near_expiry = (
            age.days_remaining is not None and age.days_remaining <= refresh_lead
        )
        # Refresh when logged out, or proactively before access-token expiry.
        if snap.logged_in and not near_expiry:
            return

        try:
            error = await asyncio.to_thread(session.ensure_session)
            if error:
                self.logger.info(
                    "robinhood_silent_refresh_pending",
                    extra={"event_type": "robinhood_auth", "error": error},
                )
        except Exception as exc:
            self.logger.warning(
                "robinhood_silent_refresh_failed",
                extra={"event_type": "robinhood_auth", "error": str(exc)},
            )

    async def _maybe_alert_robinhood_session(self) -> None:
        """One notification when logged out / rate-limited; reset after login."""
        if self.settings.broker_backend != "robinhood":
            return
        if not self.alert_service and not self._supervisor_enabled():
            return

        session = self._robinhood_session_manager()
        if session is None:
            return

        try:
            snap = session.snapshot()
            if snap.logged_in:
                clear_session_alert()
                if self.grokbot_webhook is not None:
                    self.grokbot_webhook.clear_prefix("robinhood_logged_out")
                return

            # Intentional dashboard reauth clears logged_in mid-flight; don't
            # spam "not logged in" while the operator is approving on phone.
            reauth = session.reauth_snapshot()
            if reauth.status == "awaiting_approval" or snap.last_error == "reauth_in_progress":
                return

            error = snap.last_error or "robinhood_login_required"
            status = "rate_limited" if error == "robinhood_rate_limited" else "logged_out"
            if not should_alert_session_status(status):
                return

            if status == "rate_limited":
                hours = max(
                    1,
                    int(round(self.settings.robinhood_login_429_backoff_seconds / 3600)),
                )
                text = (
                    f"Robinhood API rate-limited. Auto-login paused ~{hours}h. "
                    "After the cool-down, use dashboard Refresh RH auth once."
                )
            else:
                text = (
                    "Robinhood is not logged in. The bot will not place live orders. "
                    "Use dashboard Refresh RH auth (approve on phone) when ready."
                )

            if self.alert_service is not None:
                await self.alert_service.send(
                    "robinhood_logged_out",
                    {"status": status, "error": error, "text": text},
                    key=f"robinhood_logged_out:{status}",
                )
            self._supervisor_emit(
                "robinhood_logged_out",
                {"status": status, "error": error, "text": text},
                dedupe_key=f"robinhood_logged_out:{status}",
            )
            mark_session_alert_sent(status)
        except Exception as exc:
            self.logger.warning(
                "robinhood_session_alert_failed",
                extra={"event_type": "robinhood_auth", "error": str(exc)},
            )

    async def _maybe_alert_robinhood_auth_age(self) -> None:
        if self.settings.broker_backend != "robinhood":
            return
        if not self.alert_service and not self._supervisor_enabled():
            return
        try:
            age = compute_auth_age(
                max_age_days=self.settings.robinhood_pickle_max_age_days,
                warn_days=self.settings.robinhood_pickle_warn_days,
            )
            if age.status == "ok":
                if self.grokbot_webhook is not None:
                    self.grokbot_webhook.clear_prefix("robinhood_auth_expiring")
                return
            if not should_alert_auth_status(age.status):
                return
            days = age.days_remaining
            text = (
                f"Robinhood auth {age.status}: "
                f"{f'{days:.1f}d remaining' if days is not None else 'age unknown'}. "
                "Use dashboard Refresh RH auth or scripts/rh_reauth.sh."
            )
            if self.alert_service is not None:
                await self.alert_service.send(
                    "robinhood_auth_age",
                    {
                        "status": age.status,
                        "days_remaining": age.days_remaining,
                        "age_days": age.age_days,
                        "text": text,
                    },
                    key=f"robinhood_auth_age:{age.status}",
                )
            self._supervisor_emit(
                "robinhood_auth_expiring",
                {
                    "status": age.status,
                    "days_remaining": age.days_remaining,
                    "age_days": age.age_days,
                    "text": text,
                },
                dedupe_key=f"robinhood_auth_expiring:{age.status}",
            )
            mark_auth_alert_sent(age.status)
        except Exception as exc:
            self.logger.warning(
                "robinhood_auth_age_alert_failed",
                extra={"event_type": "robinhood_auth", "error": str(exc)},
            )

    async def _maybe_digest_checkpoints(self) -> None:
        if not self.settings.daily_digest_enabled:
            return
        from datetime import datetime, timezone

        et = to_eastern(datetime.now(timezone.utc))
        date_key = digest_date_et(et)
        current = et.time()
        for boundary, name in DIGEST_CHECKPOINTS:
            if current < boundary:
                continue
            if self.digest_service.checkpoint_already_sent(date_key, name):
                continue
            if name == "finalize":
                row = await asyncio.to_thread(self.digest_service.finalize, date_key)
                if row is not None and self.alert_service and self.settings.daily_digest_send_webhook:
                    payload = self.digest_service.to_api_dict(row)
                    await self.alert_service.send(
                        "digest_complete",
                        {"text": payload.get("summary_markdown", "")[:3500], "digest_date": date_key},
                        key=f"digest_complete:{date_key}",
                    )
                self.digest_service.mark_checkpoint_sent(date_key, name)
                continue

            row = await asyncio.to_thread(self.digest_service.rebuild, date_key)
            if (
                row is not None
                and self.alert_service
                and self.settings.daily_digest_webhook_on_checkpoints
            ):
                payload = self.digest_service.to_api_dict(row)
                await self.alert_service.send(
                    "digest_checkpoint",
                    {
                        "checkpoint": name,
                        "digest_date": date_key,
                        "text": payload.get("summary_markdown", "")[:3500],
                    },
                    key=f"digest:{date_key}:{name}",
                )
            self.digest_service.mark_checkpoint_sent(date_key, name)

    def _supervisor_enabled(self) -> bool:
        return self.grokbot_webhook is not None and self.grokbot_webhook.enabled

    def _supervisor_emit(
        self,
        event_type: str,
        details: dict,
        *,
        dedupe_key: str | None = None,
        clear_keys: tuple[str, ...] = (),
    ) -> None:
        if self.grokbot_webhook is None:
            return
        self.grokbot_webhook.emit(
            event_type,
            details,
            dedupe_key=dedupe_key,
            clear_keys=clear_keys,
        )

    def _notify_uncertain_tweet(self, tweet, signals) -> None:
        uncertain = [signal for signal in signals if is_uncertain_signal(signal)]
        if not uncertain:
            return
        bot_parse = build_bot_parse(uncertain)
        with self.session_factory() as db:
            row = db.execute(select(Tweet).where(Tweet.tweet_id == tweet.tweet_id)).scalar_one_or_none()
            if row is None or row.uncertain:
                return
            row.uncertain = True
            row.bot_parse_json = json.dumps(bot_parse)
            url = row.url or f"https://x.com/{row.account}/status/{row.tweet_id}"
            text = row.text
            posted_at = row.posted_at
            fetched_at = row.fetched_at
            db.commit()
        self._supervisor_emit(
            "uncertain_tweet",
            {
                "tweet_id": tweet.tweet_id,
                "tweet_url": url,
                "tweet_text": text,
                "posted_at": _iso_utc(posted_at),
                "ingested_at": _iso_utc(fetched_at),
                "bot_parse": bot_parse,
            },
            dedupe_key=f"uncertain_tweet:{tweet.tweet_id}",
        )


    async def _hold_tweet_for_review(
        self,
        tweet,
        known_tickers: set[str],
        reason: str,
    ) -> None:
        signals = self.parser.parse(
            tweet.text,
            source_tweet_id=tweet.tweet_id,
            extra_known_tickers=known_tickers,
        )
        held = False
        for signal in signals:
            if signal.action not in {SignalAction.BUY, SignalAction.SELL}:
                continue
            signal.needs_review = True
            signal.review_reason = reason
            for manager in self.managers:
                if not manager.config.enabled:
                    continue
                await manager.record_held_signal(signal, tweet, rejection_reason=reason)
                held = True
        self.logger.info(
            "tweet_held_untradeable",
            extra={
                "event_type": "tweet_guard",
                "tweet_id": tweet.tweet_id,
                "reason": reason,
                "held_legs": held,
            },
        )

    async def _review_portfolio_update(self, tweet) -> None:
        from app.services.portfolio_sync import review_portfolio_update

        manager = next(
            (item for item in self.managers if item.config.enabled and item.id == "individual"),
            None,
        ) or next((item for item in self.managers if item.config.enabled), None)
        if manager is None:
            return
        try:
            await review_portfolio_update(
                tweet=tweet,
                manager=manager,
                session_factory=self.session_factory,
                logger=self.logger,
                sleeve_usd=self.settings.resolved_ck_portfolio_usd,
            )
        except Exception as exc:
            self.logger.warning(
                "portfolio_sync_failed",
                extra={"event_type": "portfolio_sync", "tweet_id": tweet.tweet_id, "error": str(exc)},
            )

    async def _maybe_reconcile_trades(self, now_mono: float) -> None:
        if now_mono - self._last_trade_reconcile_at < 60:
            return
        from app.services.trade_reconcile import reconcile_open_trades

        for manager in self.managers:
            if not manager.config.enabled:
                continue
            try:
                with self.session_factory() as db:
                    await reconcile_open_trades(
                        db,
                        manager.trade_status_sync,
                        logger=self.logger,
                        manager_id=manager.id,
                    )
            except Exception as exc:
                self.logger.warning(
                    "trade_reconcile_failed",
                    extra={"event_type": "trade_status", "manager_id": manager.id, "error": str(exc)},
                )
        self._last_trade_reconcile_at = now_mono


def _iso_utc(moment: datetime | None) -> str | None:
    if moment is None:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# Backward-compatible alias used in older tests/imports.
BotWorker = BotOrchestrator
