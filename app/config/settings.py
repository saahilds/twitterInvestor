from __future__ import annotations

from functools import lru_cache
from typing import Annotated, Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


class Settings(BaseSettings):
    """Runtime configuration loaded from environment variables."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_name: str = "twitter-trade-bot"
    database_url: str = "sqlite:///./trading_bot.db"

    target_account: str = "CKCapitalxx"
    poll_interval_seconds: int = 60
    # When the trading window is on, skip X fetches outside Mon–Fri 7:00–20:00 ET.
    poll_only_during_market_hours: bool = True
    dashboard_positions_refresh_seconds: int = 300
    fetch_limit: int = 20
    ignore_replies: bool = True
    ignore_retweets: bool = True
    twitter_backend: Literal["playwright", "mock"] = "playwright"
    playwright_headless: bool = False
    playwright_timeout_ms: int = 45_000
    playwright_profile_load_retries: int = 3
    playwright_user_data_dir: str = ".playwright/x-profile"
    playwright_channel: str = "chrome"
    playwright_cdp_url: str | None = None
    playwright_require_login: bool = True
    playwright_login_timeout_seconds: int = 300
    # Hard cap on one poll; on expiry the browser connection is dropped and rebuilt.
    playwright_poll_timeout_seconds: float = 600
    backfill_max_scrolls: int = 150
    backfill_scroll_pause_ms: int = 1500

    # Parser-only hints for bare ticker mentions; never used as a trading allowlist.
    known_tickers: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: [
            "ASTS",
            "EOS.AX",
            "NBIS",
            "DRAM",
            "VIVO",
            "PENG",
            "DGXX",
            "DYOR",
            "NFA",
            "AMBA",
            "VPG",
            "ADTN",
            "HLIT",
            "AAOI",
            "ADEA",
        ]
    )

    # Portfolio-relative sizing (% of CK sleeve). Explicit tweet allocations override defaults.
    default_buy_allocation_pct: float = 1.0
    standard_buy_allocation_pct_max: float = 2.0
    reload_buy_allocation_pct_max: float = 5.0
    thesis_buy_allocation_pct_min: float = 3.0
    thesis_buy_allocation_pct_max: float = 7.0
    min_trade_notional_pct: float = 0.01
    min_trade_notional_usd: float = 1.0
    cash_buffer_pct: float = 2.0
    max_sell_notional_pct: float = 25.0
    # CKCapital sleeve notional used for % buy/sell sizing (not full RH equity).
    ck_portfolio_usd: float | None = None
    # Selective-follow gates (skip upsizes / inverse ETFs / weak sizes; short round-up).
    # Default off — flip true on this machine after reviewing reject reasons.
    selective_follow_enabled: bool = False
    selective_follow_min_buy_alloc_pct: float = 2.0
    selective_follow_max_buy_entry_price: float = 150.0
    selective_follow_min_buy_entry_price: float = 20.0
    selective_follow_short_round_up_max_entry_price: float = 250.0
    selective_follow_short_round_up_max_extra_usd: float = 150.0
    # Deprecated: used only when CK_PORTFOLIO_USD is unset.
    simulation_portfolio_usd: float | None = None
    cooldown_seconds: int = 300
    duplicate_window_seconds: int = 300

    signal_parser_backend: Literal["keywords", "hybrid"] = "hybrid"
    signal_ml_min_confidence: float = 0.35
    signal_ml_min_margin: float = 0.06
    signal_trade_header_review_confidence: float = 0.5
    # Without a Trade header, BUY/SELL only if confidence clears this bar.
    signal_non_header_min_confidence: float = 0.90
    default_sell_fraction: float = 1.0
    min_sell_notional_usd: float = 1.0
    watchlist_stale_days: int = 30
    watchlist_max_conviction_score: float = 5.0

    chart_ytd_baseline_usd: float = 5000.0

    simulation_mode: bool = True
    enable_live_trading: bool = False
    broker_backend: Literal["robinhood", "mock"] = "robinhood"
    order_execution_mode: Literal["limit_at_ask", "fractional_market"] = "limit_at_ask"
    # Preferred TIF for whole-share orders. Fractional qty always forces gfd
    # (Robinhood rejects GTC on fractional equity orders).
    order_time_in_force: Literal["gtc", "gfd"] = "gtc"
    # Allow Robinhood non-regular sessions (extended + 24 Hour Market / all_day).
    order_extended_hours: bool = True
    # Phase 2: paper stops by default; flip true only after you validate fills.
    enable_live_stop_orders: bool = False
    trading_window_enabled: bool = True
    # Queue BUY/SELL outside bot-active hours (Mon–Fri 7:00–20:00 ET). Inside that
    # window we place with the live RH session (regular / extended). Overnight ATS
    # is not actively polled. RTH hard-fails can still get one EH retry.
    defer_outside_market_hours: bool = True
    us_symbols_only: bool = True
    max_trades_per_ticker_per_day: int = 1
    daily_limit_counts_simulation: bool = False
    robinhood_username: str | None = None
    robinhood_password: str | None = None
    robinhood_mfa_secret: str | None = None
    robinhood_account: str | None = None
    bot_managers: str | None = None
    bot_managers_enable_all: bool = False
    robinhood_login_retry_seconds: int = 300
    # Device-approval 429s need a long cool-down; pyhood observes 5–10 min lockouts,
    # but approval-poll spam has locked us for hours — keep a multi-hour floor.
    robinhood_login_429_backoff_seconds: int = 21600
    robinhood_session_validate_seconds: int = 120
    # Observed RH access-token life is ~5–8 days; refresh before hard expiry.
    robinhood_pickle_max_age_days: float = 6.0
    robinhood_pickle_warn_days: float = 1.0
    # Proactively exchange refresh_token this many days before max age (no phone).
    robinhood_refresh_before_expiry_days: float = 2.0
    # Give the phone tap enough time; early 429 abort was burning the one try.
    robinhood_reauth_timeout_seconds: int = 420
    robinhood_reauth_poll_seconds: float = 20.0
    # 0 = wait until timeout instead of failing after N empty/429 polls.
    robinhood_reauth_max_empty_polls: int = 0
    # Skip get_prompts_status (429 hotspot); wait for /robinhood/reauth/confirm-approval.
    robinhood_reauth_skip_status_poll: bool = True
    # How often maintenance may attempt a silent OAuth refresh (not password login).
    robinhood_refresh_check_seconds: int = 3600

    log_level: str = "INFO"
    log_file: str = "logs/bot.log"
    log_max_bytes: int = 2_000_000
    log_backup_count: int = 5

    pnl_include_simulation: bool = True
    pnl_quote_cache_seconds: int = 60

    alert_webhook_url: str | None = None
    alert_enabled: bool = True
    # Deep link included in ntfy bodies (Tailscale / LAN dashboard).
    alert_dashboard_url: str = "http://100.125.147.2:8000/dashboard"
    alert_on_live_trades: bool = True
    alert_on_rejected_signals: bool = False
    alert_rejected_reasons: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: [
            "insufficient_cash",
            "not_in_portfolio",
            "insufficient_cash_data",
        ]
    )
    alert_on_worker_errors: bool = True
    alert_cooldown_seconds: int = 60
    # One alert after this many failed tweet polls in a row, plus one when fetching recovers.
    x_feed_down_alert_after_failures: int = 5
    # Dead man's switch (e.g. healthchecks.io): pinged while the bot is healthy; the
    # service alerts you when pings stop (PC off, internet down, bot hung).
    heartbeat_ping_url: str | None = None
    heartbeat_interval_seconds: int = 120

    # External supervisor (Saahil's Grok Bot). Both off unless the URL / flag is set.
    grokbot_webhook_url: str | None = None
    grokbot_webhook_secret: str | None = None
    grokbot_webhook_timeout_seconds: float = 3.0
    grokbot_webhook_retries: int = 2
    external_decisions_enabled: bool = False
    external_decision_secret: str | None = None
    external_decision_max_age_minutes: int = 15
    external_decision_max_trades: int = 3
    external_decision_rate_limit_per_minute: int = 30

    snapshot_enabled: bool = True
    snapshot_interval_seconds: int = 300

    daily_digest_enabled: bool = True
    daily_digest_live_update: bool = True
    daily_digest_send_webhook: bool = True
    daily_digest_webhook_on_checkpoints: bool = False
    daily_digest_rebuild_interval_seconds: int = 300

    @field_validator("known_tickers", mode="before")
    @classmethod
    def parse_known_tickers(cls, value: object) -> list[str]:
        if isinstance(value, str):
            return [ticker.strip().upper() for ticker in value.split(",") if ticker.strip()]
        if isinstance(value, list):
            return [str(ticker).strip().upper() for ticker in value if str(ticker).strip()]
        raise ValueError("KNOWN_TICKERS must be a comma-separated string or list")

    @field_validator("playwright_cdp_url", mode="before")
    @classmethod
    def normalize_playwright_cdp_url(cls, value: object) -> str | None:
        if value is None:
            return None
        text = str(value).strip()
        return text or None

    @field_validator("alert_rejected_reasons", mode="before")
    @classmethod
    def parse_alert_rejected_reasons(cls, value: object) -> list[str]:
        if value is None:
            return []
        if isinstance(value, str):
            return [part.strip() for part in value.split(",") if part.strip()]
        if isinstance(value, list):
            return [str(part).strip() for part in value if str(part).strip()]
        raise ValueError("ALERT_REJECTED_REASONS must be a comma-separated string or list")

    @field_validator(
        "alert_webhook_url",
        "heartbeat_ping_url",
        "grokbot_webhook_url",
        "grokbot_webhook_secret",
        "external_decision_secret",
        mode="before",
    )
    @classmethod
    def normalize_alert_webhook_url(cls, value: object) -> str | None:
        if value is None:
            return None
        text = str(value).strip()
        return text or None

    @field_validator("poll_interval_seconds")
    @classmethod
    def validate_poll_interval(cls, value: int) -> int:
        if value < 60:
            return 60
        if value > 3600:
            return 3600
        return value

    @property
    def live_trading_enabled(self) -> bool:
        """Live trading is only enabled with explicit flag and simulation off."""
        return self.enable_live_trading and not self.simulation_mode

    @property
    def resolved_ck_portfolio_usd(self) -> float:
        """CK sleeve % base; falls back to legacy SIMULATION_PORTFOLIO_USD if needed."""
        if self.ck_portfolio_usd and self.ck_portfolio_usd > 0:
            return float(self.ck_portfolio_usd)
        if self.simulation_portfolio_usd is not None and self.simulation_portfolio_usd > 0:
            return float(self.simulation_portfolio_usd)
        return 10_000.0


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return a cached settings instance for process lifetime."""
    return Settings()
