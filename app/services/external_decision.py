"""Signed supervisor decisions. Every order still goes through AccountManager."""

from __future__ import annotations

import hashlib
import hmac
import json
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config.settings import Settings
from app.models.db_models import ExternalDecision, SignalAction, Trade, Tweet
from app.models.schemas import IngestedTweet, TradeSignal
from app.parsing.option_guard import (
    contains_option_fields,
    is_option_like_ticker,
    is_plain_equity_ticker,
)
from app.risk.market_hours import is_within_bot_active_hours
from app.services.account_manager import AccountManager

_MAX_BODY_BYTES = 65_536
_RATIONALE_MAX = 4_000
_SIZE_FIELDS = ("allocation_pct", "sell_fraction")
_FAILED_TRADE_STATUSES = frozenset({"failed", "rejected", "cancelled", "canceled"})


def decisions_enabled(settings: Settings) -> bool:
    return bool(settings.external_decisions_enabled and (settings.external_decision_secret or "").strip())


def verify_request_signature(
    *,
    secret: str,
    timestamp: str | None,
    signature: str | None,
    body: bytes,
    now: float | None = None,
    skew_seconds: int = 300,
) -> str | None:
    """Return an error code, or None when the signature is fresh and valid.

    Signed message is ``<X-Timestamp>.<raw body>``. Comparison is constant-time.
    """
    if not timestamp or not signature:
        return "missing_auth"
    try:
        ts = int(str(timestamp).strip())
    except ValueError:
        return "bad_timestamp"
    current = time.time() if now is None else now
    if abs(current - ts) > skew_seconds:
        return "stale_timestamp"
    mac = hmac.new(
        secret.encode("utf-8"),
        str(timestamp).strip().encode("utf-8") + b"." + body,
        hashlib.sha256,
    )
    expected = "sha256=" + mac.hexdigest()
    presented = signature.strip().lower()
    if len(presented) != len(expected):
        hmac.compare_digest(expected, expected)
        return "bad_signature"
    if not hmac.compare_digest(presented, expected):
        return "bad_signature"
    return None


class RateLimiter:
    """Fixed one-minute window, per key (client address)."""

    def __init__(self, per_minute: int) -> None:
        self.per_minute = max(1, int(per_minute))
        self._hits: list[tuple[str, float]] = []
        self._lock = threading.Lock()

    def allow(self, key: str) -> bool:
        now = time.monotonic()
        with self._lock:
            self._hits = [(item_key, ts) for item_key, ts in self._hits if now - ts < 60]
            recent = [ts for item_key, ts in self._hits if item_key == key]
            if len(recent) >= self.per_minute:
                return False
            self._hits.append((key, now))
            return True


@dataclass(slots=True)
class DecisionOutcome:
    status_code: int
    body: dict
    store: bool = False


def _as_utc(moment: datetime) -> datetime:
    if moment.tzinfo is None:
        return moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def _iso(moment: datetime | None) -> str | None:
    if moment is None:
        return None
    return _as_utc(moment).strftime("%Y-%m-%dT%H:%M:%SZ")


class ExternalDecisionService:
    def __init__(
        self,
        *,
        settings: Settings,
        session_factory: Callable[[], Session],
        get_manager: Callable[[], AccountManager | None],
        is_paused: Callable[[], bool],
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.settings = settings
        self.session_factory = session_factory
        self.get_manager = get_manager
        self.is_paused = is_paused
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._guard = threading.Lock()
        self._tweet_locks: dict[str, threading.Lock] = {}

    def _lock_for(self, tweet_id: str) -> threading.Lock:
        with self._guard:
            lock = self._tweet_locks.get(tweet_id)
            if lock is None:
                lock = threading.Lock()
                self._tweet_locks[tweet_id] = lock
            return lock

    async def decide(self, payload: dict) -> DecisionOutcome:
        tweet_id = payload.get("tweet_id")
        if not isinstance(tweet_id, str) or not tweet_id.strip():
            return DecisionOutcome(422, {"detail": "tweet_id_required"})
        tweet_id = tweet_id.strip()
        with self._lock_for(tweet_id):
            stored = self._stored_result(tweet_id)
            if stored is not None:
                return DecisionOutcome(200, stored)
            return await self._decide_unlocked(tweet_id, payload)

    async def _decide_unlocked(self, tweet_id: str, payload: dict) -> DecisionOutcome:
        with self.session_factory() as db:
            tweet = db.execute(select(Tweet).where(Tweet.tweet_id == tweet_id)).scalar_one_or_none()
            if tweet is None:
                return DecisionOutcome(404, {"detail": "tweet_not_found"})
            if not tweet.uncertain:
                return DecisionOutcome(422, {"detail": "not_uncertain"})
            posted = _as_utc(tweet.posted_at)
            age_minutes = (self._clock() - posted).total_seconds() / 60.0
            if age_minutes > float(self.settings.external_decision_max_age_minutes):
                return DecisionOutcome(422, {"detail": "tweet_too_old"})
            ingested = _tweet_to_ingested(tweet)

        if self.is_paused():
            return self._terminal(tweet_id, "bot_paused", payload, store=False)

        if self.settings.trading_window_enabled and not is_within_bot_active_hours(self._clock()):
            return self._terminal(tweet_id, "outside_trading_window", payload, store=False)

        if contains_option_fields(payload) or _any_option_ticker(payload):
            outcome = self._terminal(tweet_id, "options_not_supported", payload, store=True)
            self._store(tweet_id, outcome.body)
            return outcome

        confidence_error = _confidence_error(payload.get("confidence"))
        if confidence_error:
            return DecisionOutcome(422, {"detail": confidence_error})
        rationale = payload.get("rationale")
        if not isinstance(rationale, str) or not rationale.strip():
            return DecisionOutcome(422, {"detail": "rationale_required"})
        if len(rationale) > _RATIONALE_MAX:
            return DecisionOutcome(422, {"detail": "rationale_too_long"})
        rationale = rationale.strip()

        structural = _structural_problem(
            payload,
            max_trades=int(self.settings.external_decision_max_trades),
        )
        if structural == "trades_required":
            return DecisionOutcome(422, {"detail": "trades_required"})
        if structural == "needs_human":
            outcome = self._terminal(tweet_id, "needs_human", payload, store=True)
            self._store(tweet_id, outcome.body)
            return outcome

        manager = self.get_manager()
        if manager is None:
            return DecisionOutcome(503, {"detail": "no_account_manager"})

        trades = payload.get("trades")
        assert isinstance(trades, list)
        results: list[dict] = []
        any_accepted = False
        for trade in trades:
            try:
                row = await self._execute_one(
                    manager,
                    ingested,
                    trade,
                    confidence=float(payload["confidence"]),
                    rationale=rationale,
                )
            except Exception as exc:
                row = {
                    "ticker": str(trade.get("ticker") or "").strip().upper(),
                    "action": trade.get("action"),
                    "accepted": False,
                    "reason": "execution_error",
                    "order_id": None,
                    "detail": str(exc)[:300],
                }
            results.append(row)
            any_accepted = any_accepted or bool(row["accepted"])

        body = {
            "tweet_id": tweet_id,
            "accepted": any_accepted and all(row["accepted"] for row in results),
            "reason": None if any_accepted and all(row["accepted"] for row in results) else _summary_reason(results),
            "trades": results,
        }
        if any_accepted and all(row["accepted"] for row in results):
            body["reason"] = None
        self._store(tweet_id, body)
        return DecisionOutcome(200, body, store=True)

    async def _execute_one(
        self,
        manager: AccountManager,
        tweet: IngestedTweet,
        trade: dict,
        *,
        confidence: float,
        rationale: str,
    ) -> dict:
        ticker = str(trade.get("ticker") or "").strip().upper()
        action = str(trade.get("action") or "").strip().upper()
        base = {"ticker": ticker, "action": action, "accepted": False, "reason": None, "order_id": None}

        # Crash after place but before decision store: treat the existing row as done.
        prior = self._existing_grokbot_trade(tweet.tweet_id, ticker)
        if prior is not None:
            order_id, status, error = prior
            if status in _FAILED_TRADE_STATUSES:
                base["reason"] = error or status or "trade_failed"
                base["order_id"] = order_id
                return base
            base["accepted"] = True
            base["reason"] = "accepted"
            base["order_id"] = order_id
            return base

        sell_fraction = trade.get("sell_fraction")
        allocation_pct = trade.get("allocation_pct")
        if action == "SELL" and sell_fraction is not None and float(sell_fraction) > 1:
            base["reason"] = "short_not_allowed"
            return base

        signal = TradeSignal(
            source_tweet_id=tweet.tweet_id,
            ticker=ticker,
            action=SignalAction(action),
            confidence=confidence,
            strength="strong",
            score=8,
            raw_text=tweet.text,
            portfolio_allocation_pct=float(allocation_pct) if allocation_pct is not None else None,
            sell_fraction=float(sell_fraction) if sell_fraction is not None else None,
            # Explicit fraction is still capped by max_sell_notional unless we mark
            # it explicit. Leave it non-explicit so the portfolio sell cap applies.
            # Fraction > 1 never reaches here.
            sell_sizing_explicit=False,
        )
        result = await manager.evaluate_and_execute(
            signal,
            tweet,
            as_of=self._clock(),
            source="grokbot",
            rationale=rationale,
            allow_defer=False,
        )
        reason = result.rejection_reason
        if reason and reason.startswith("not_in_portfolio"):
            base["reason"] = "short_not_allowed"
            return base
        if reason == "outside_trading_window" or reason == "outside_market_hours":
            base["reason"] = reason
            return base
        # Duplicate after a prior grokbot fill (same crash window as above).
        if reason and reason.startswith("duplicate_tweet"):
            prior = self._existing_grokbot_trade(tweet.tweet_id, ticker)
            if prior is not None:
                order_id, status, error = prior
                if status not in _FAILED_TRADE_STATUSES:
                    base["accepted"] = True
                    base["reason"] = "accepted"
                    base["order_id"] = order_id
                    return base
        if not result.allowed or result.trade_id is None:
            base["reason"] = reason or "rejected"
            return base

        order_id, status, error = self._trade_outcome(result.trade_id)
        if status in _FAILED_TRADE_STATUSES:
            base["reason"] = error or status or "trade_failed"
            base["order_id"] = order_id
            return base
        base["accepted"] = True
        base["reason"] = reason or "accepted"
        base["order_id"] = order_id
        return base

    def _trade_outcome(self, trade_id: int) -> tuple[str | None, str | None, str | None]:
        with self.session_factory() as db:
            trade = db.get(Trade, trade_id)
            if trade is None:
                return None, None, None
            return trade.broker_order_id, trade.status, trade.error_message

    def _existing_grokbot_trade(
        self, tweet_id: str, ticker: str
    ) -> tuple[str | None, str | None, str | None] | None:
        with self.session_factory() as db:
            trade = db.execute(
                select(Trade)
                .where(
                    Trade.source_tweet_id == tweet_id,
                    Trade.ticker == ticker,
                    Trade.source == "grokbot",
                )
                .order_by(Trade.id.desc())
            ).scalar_one_or_none()
            if trade is None:
                return None
            return trade.broker_order_id, trade.status, trade.error_message

    def _stored_result(self, tweet_id: str) -> dict | None:
        with self.session_factory() as db:
            row = db.execute(
                select(ExternalDecision).where(ExternalDecision.tweet_id == tweet_id)
            ).scalar_one_or_none()
            if row is None or not row.result_json:
                return None
            loaded = json.loads(row.result_json)
            return loaded if isinstance(loaded, dict) else None

    def _store(self, tweet_id: str, body: dict) -> None:
        with self.session_factory() as db:
            row = db.execute(
                select(ExternalDecision).where(ExternalDecision.tweet_id == tweet_id)
            ).scalar_one_or_none()
            encoded = json.dumps(body)
            if row is None:
                db.add(ExternalDecision(tweet_id=tweet_id, result_json=encoded))
            elif not row.result_json:
                row.result_json = encoded
            db.commit()

    def _terminal(self, tweet_id: str, reason: str, payload: dict, *, store: bool) -> DecisionOutcome:
        trades = payload.get("trades")
        rows: list[dict] = []
        if isinstance(trades, list):
            for trade in trades:
                if not isinstance(trade, dict):
                    continue
                rows.append(
                    {
                        "ticker": str(trade.get("ticker") or "").strip().upper() or None,
                        "action": trade.get("action"),
                        "accepted": False,
                        "reason": reason,
                        "order_id": None,
                    }
                )
        body = {
            "tweet_id": tweet_id,
            "accepted": False,
            "reason": reason,
            "trades": rows,
        }
        return DecisionOutcome(200, body, store=store)


def _tweet_to_ingested(tweet: Tweet) -> IngestedTweet:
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


def _any_option_ticker(payload: dict) -> bool:
    trades = payload.get("trades")
    if not isinstance(trades, list):
        return False
    for trade in trades:
        if isinstance(trade, dict) and is_option_like_ticker(str(trade.get("ticker") or "")):
            return True
    return False


def _confidence_error(value: object) -> str | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return "confidence_required"
    if not 0.0 <= float(value) <= 1.0:
        return "confidence_out_of_range"
    return None


def _structural_problem(payload: dict, *, max_trades: int) -> str | None:
    """Return needs_human / trades_required, or None when each leg is a simple equity trade.

    Option detection is handled before this runs.
    """
    trades = payload.get("trades")
    if not isinstance(trades, list) or len(trades) == 0:
        return "trades_required"
    if len(trades) > max_trades:
        return "needs_human"
    seen: set[str] = set()
    for trade in trades:
        if not isinstance(trade, dict):
            return "needs_human"
        extra = {str(key) for key in trade.keys()} - {"ticker", "action", "allocation_pct", "sell_fraction"}
        if extra:
            return "needs_human"
        action = trade.get("action")
        if action not in {"BUY", "SELL"}:
            return "needs_human"
        ticker = str(trade.get("ticker") or "").strip().upper()
        if not is_plain_equity_ticker(ticker):
            return "needs_human"
        if ticker in seen:
            return "needs_human"
        seen.add(ticker)
        sizes = [name for name in _SIZE_FIELDS if trade.get(name) is not None]
        if len(sizes) > 1:
            return "needs_human"
        if action == "BUY" and "sell_fraction" in sizes:
            return "needs_human"
        if action == "SELL" and "allocation_pct" in sizes:
            return "needs_human"
        if "allocation_pct" in sizes:
            try:
                pct = float(trade["allocation_pct"])
            except (TypeError, ValueError):
                return "needs_human"
            if pct <= 0 or pct > 100:
                return "needs_human"
        if "sell_fraction" in sizes:
            try:
                fraction = float(trade["sell_fraction"])
            except (TypeError, ValueError):
                return "needs_human"
            if fraction <= 0:
                return "needs_human"
            # fraction > 1 is a short, rejected per trade later (not needs_human).
    return None


def _summary_reason(results: list[dict]) -> str | None:
    reasons = [row.get("reason") for row in results if not row.get("accepted") and row.get("reason")]
    if not reasons:
        return None
    if len(set(reasons)) == 1:
        return str(reasons[0])
    return "partial"


MAX_BODY_BYTES = _MAX_BODY_BYTES
