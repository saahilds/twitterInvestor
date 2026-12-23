from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field, computed_field

from app.models.db_models import SignalAction
from app.parsing.buy_conviction import BuyConviction
from app.parsing.watch_conviction import WatchConviction


class IngestedTweet(BaseModel):
    tweet_pk: int
    tweet_id: str
    account: str
    text: str
    posted_at: datetime
    fetched_at: datetime
    is_reply: bool
    is_retweet: bool
    text_truncated: bool = False
    media_urls: list[str] = Field(default_factory=list)


class TradeSignal(BaseModel):
    source_tweet_id: str
    ticker: str | None = None
    action: SignalAction = SignalAction.IGNORE
    confidence: float = 0.0
    strength: str = "none"
    score: int = 0
    raw_text: str
    suggested_trade_usd: float = 0.0
    portfolio_allocation_pct: float | None = None
    sell_fraction: float | None = None
    target_portfolio_pct: float | None = None
    sell_sizing_explicit: bool = False
    stop_price: float | None = None
    stop_replace: bool = False
    buy_conviction: BuyConviction | None = None
    watch_conviction: WatchConviction | None = None
    needs_review: bool = False
    review_reason: str | None = None
    # Set when a non-header BUY/SELL was dropped for low confidence (action stays IGNORE).
    uncertain: bool = False
    uncertain_reason: str | None = None
    candidate_action: SignalAction | None = None
    candidate_confidence: float | None = None
    # Swing Trade Exit: sell only this bot's swing shares, not the whole account.
    swing_exit: bool = False
    # Sell-to-open. Sized as a percent of the sleeve, capped by cash.
    open_short: bool = False
    # Buy-to-close. Quantity cannot exceed the open short.
    cover_short: bool = False
    # Stated "at $X" price for a short or a cover.
    entry_price: float | None = None


class RiskCheckResult(BaseModel):
    allowed: bool
    reason: str
    normalized_trade_usd: float | None = None
    is_new_ticker: bool = False
    sell_fraction: float | None = None
    sell_quantity: float | None = None


class BrokerOrderResult(BaseModel):
    status: str
    order_id: str | None = None
    simulation: bool = True
    quantity: float | None = None
    order_type: str | None = None
    ask_price: float | None = None
    limit_price: float | None = None
    fill_price: float | None = None
    error_message: str | None = None
    account_number: str | None = None
    raw_response: dict | None = None


class TweetRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    tweet_id: str
    account: str
    text: str
    posted_at: datetime
    fetched_at: datetime
    is_reply: bool
    is_retweet: bool
    url: str | None


class ParsedSignalRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    source_tweet_id: str
    ticker: str | None
    action: SignalAction
    confidence: float
    strength: str
    score: int
    suggested_trade_usd: float
    rejection_reason: str | None
    watch_conviction: str | None = None
    target_portfolio_pct: float | None = None
    manager_id: str
    created_at: datetime


class TradeRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    parsed_signal_id: int
    source_tweet_id: str | None
    ticker: str
    action: SignalAction
    amount_usd: float
    quantity: float | None
    status: str
    simulation: bool
    broker_order_id: str | None
    order_type: str | None
    ask_price: float | None
    limit_price: float | None
    fill_price: float | None
    error_message: str | None
    account_number: str | None
    manager_id: str
    source: str = "parser"
    rationale: str | None = None
    created_at: datetime
    updated_at: datetime
    ck_fill_price: float | None = None
    fill_gap: float | None = None
    fill_gap_pct: float | None = None


class HealthResponse(BaseModel):
    status: str = "ok"
    worker_running: bool
    worker_paused: bool
    simulation_mode: bool
    live_trading_enabled: bool
    order_execution_mode: str
    trading_window_enabled: bool
    defer_outside_market_hours: bool = True
    within_market_hours: bool
    target_account: str
    poll_interval_seconds: int = 60
    dashboard_positions_refresh_seconds: int = 300
    default_buy_allocation_pct: float = 1.0
    robinhood_logged_in: bool | None = None
    robinhood_auth_error: str | None = None
    robinhood_auth_retry_in_seconds: int | None = None
    robinhood_auth_last_at: datetime | None = None
    robinhood_auth_age_days: float | None = None
    robinhood_auth_days_remaining: float | None = None
    robinhood_auth_refresh_due_at: datetime | None = None
    robinhood_auth_status: str | None = None
    robinhood_reauth_status: str | None = None
    robinhood_reauth_prompt_ready: bool | None = None
    robinhood_reauth_code_needed: bool | None = None
    robinhood_reauth_challenge_type: str | None = None
    x_feed_last_success_at: datetime | None = None
    x_feed_consecutive_failures: int = 0
    x_feed_last_error: str | None = None
    restart_supported: bool = False
    managers: list[ManagerStateSnapshot] = Field(default_factory=list)
    active_manager: str | None = None


class RobinhoodReauthStatusResponse(BaseModel):
    status: str
    started_at: datetime | None = None
    finished_at: datetime | None = None
    error: str | None = None
    message: str | None = None
    prompt_ready: bool = False
    approval_confirmed: bool = False
    code_needed: bool = False
    challenge_type: str | None = None


class RobinhoodReauthCodeRequest(BaseModel):
    code: str


class DashboardSignalLegRead(BaseModel):
    """One parsed leg on a tweet card (multi-leg alerts show several)."""

    signal_id: int
    action: str
    ticker: str | None = None
    confidence: float | None = None
    rejection_reason: str | None = None
    buy_conviction: str | None = None
    traded: bool = False
    trade_status: str | None = None
    trade_amount_usd: float | None = None
    label_action: str | None = None
    source: str | None = None
    rationale: str | None = None
    open_short: bool = False
    cover_short: bool = False
    ck_fill_price: float | None = None
    our_fill_price: float | None = None


class DashboardTweetRead(TweetRead):
    signal_action: str | None = None
    signal_ticker: str | None = None
    signal_confidence: float | None = None
    signal_rejection_reason: str | None = None
    buy_conviction: str | None = None
    traded: bool = False
    trade_status: str | None = None
    trade_amount_usd: float | None = None
    feedback_correct_action: str | None = None
    signal_open_short: bool = False
    signal_cover_short: bool = False
    uncertain: bool = False
    signals: list[DashboardSignalLegRead] = Field(default_factory=list)


class FillQualityRead(BaseModel):
    trade_id: int
    created_at: datetime
    ticker: str
    action: str
    quantity: float | None = None
    amount_usd: float
    our_fill_price: float | None = None
    ck_fill_price: float | None = None
    fill_gap: float | None = None
    fill_gap_pct: float | None = None
    avg_cost: float | None = None
    our_realized_pnl: float | None = None
    our_realized_pnl_pct: float | None = None
    ck_entry_price: float | None = None
    ck_return_pct: float | None = None
    source_tweet_id: str | None = None
    tweet_text: str | None = None


class FillQualitySummaryRead(BaseModel):
    fill_count: int
    priced_fill_count: int
    avg_gap_pct: float | None = None
    sell_count: int
    our_closed_count: int
    our_realized_pnl: float | None = None
    our_realized_pnl_pct: float | None = None
    our_avg_return_pct: float | None = None
    ck_closed_count: int
    ck_avg_return_pct: float | None = None
    pnl_mode: str = "realized"


class FillQualityDashboardRead(BaseModel):
    rows: list[FillQualityRead]
    summary: FillQualitySummaryRead


class ParserFeedbackCreate(BaseModel):
    tweet_id: str
    correct_action: SignalAction
    note: str | None = None


class ParserFeedbackRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    tweet_id: str
    tweet_text: str
    parser_action: SignalAction
    parser_ticker: str | None
    correct_action: SignalAction
    note: str | None
    created_at: datetime
    exported_at: datetime | None


class ReviewQueueItem(BaseModel):
    signal_id: int
    tweet_id: str
    tweet_text: str
    ticker: str | None
    action: SignalAction
    confidence: float
    review_reason: str | None
    posted_at: datetime | None
    created_at: datetime
    manager_id: str


class ReviewQueueLabelCreate(BaseModel):
    action: SignalAction
    labeled_by: str = "dashboard"


class ReviewQueueLabelRead(BaseModel):
    signal_id: int
    tweet_id: str
    ticker: str | None
    action: SignalAction
    needs_review: bool
    label_id: int


class SignalCorrectRequest(BaseModel):
    action: SignalAction
    execute: bool = True
    # Required to place again when a non-failed live trade already exists.
    force: bool = False
    portfolio_allocation_pct: float | None = None
    sell_fraction: float | None = None
    stop_price: float | None = None
    labeled_by: str = "dashboard"


class SignalCorrectResponse(BaseModel):
    signal_id: int
    tweet_id: str
    ticker: str | None
    action: SignalAction
    label_id: int
    executed: bool = False
    trade_id: int | None = None
    rejection_reason: str | None = None


class AddMissingLegRequest(BaseModel):
    ticker: str
    action: SignalAction
    execute: bool = True
    force: bool = False
    portfolio_allocation_pct: float | None = None
    sell_fraction: float | None = None
    stop_price: float | None = None
    segment_text: str | None = None
    labeled_by: str = "dashboard"


class AddMissingLegResponse(BaseModel):
    signal_id: int
    tweet_id: str
    ticker: str
    action: SignalAction
    label_id: int
    executed: bool = False
    trade_id: int | None = None
    rejection_reason: str | None = None


class AdminActionItem(BaseModel):
    item_key: str
    kind: str
    title: str
    detail: str | None = None
    tweet_id: str | None = None
    signal_id: int | None = None
    trade_id: int | None = None
    ticker: str | None = None
    action: str | None = None
    created_at: datetime | None = None
    primary: str | None = None


class AdminActionDismissRequest(BaseModel):
    dismissed_by: str = "dashboard"


class DailyDigestRead(BaseModel):
    digest_date: str
    status: str
    current_period: str
    summary_markdown: str = ""
    periods: dict = Field(default_factory=dict)
    trades_day: list[str] = Field(default_factory=list)
    rejected_day: list[str] = Field(default_factory=list)
    informational_day: list[str] = Field(default_factory=list)
    stats: dict = Field(default_factory=dict)
    last_rebuilt_at: str | None = None
    completed_at: str | None = None


class WorkerControlResponse(BaseModel):
    running: bool
    paused: bool
    message: str


class WorkerStateSnapshot(BaseModel):
    running: bool
    paused: bool
    iteration_count: int = Field(default=0)
    last_error: str | None = None


class ManagerStateSnapshot(BaseModel):
    manager_id: str
    account_number: str | None = None
    paused: bool = False
    enabled: bool = True


class OrchestratorStateSnapshot(BaseModel):
    running: bool
    paused: bool
    iteration_count: int = Field(default=0)
    last_error: str | None = None
    managers: list[ManagerStateSnapshot] = Field(default_factory=list)


class TickerPnlRead(BaseModel):
    ticker: str
    shares_held: float
    avg_cost_basis: float
    cost_basis_open: float
    last_price: float | None
    market_value: float | None
    realized_pnl: float
    unrealized_pnl: float | None
    unrealized_pnl_pct: float | None
    total_pnl: float
    buy_count: int
    sell_count: int


class PortfolioPnlResponse(BaseModel):
    tickers: list[TickerPnlRead]
    realized_pnl_total: float
    unrealized_pnl_total: float
    total_pnl: float
    include_simulation: bool
    prices_as_of: str
    manager_id: str | None = None
    grokbot_trade_count: int = 0


class RobinhoodHoldingRead(BaseModel):
    ticker: str
    quantity: float
    average_cost: float
    last_price: float | None
    market_value: float | None
    cost_basis: float
    unrealized_pnl: float | None
    unrealized_pnl_pct: float | None


class BrokerHoldingsSnapshot(BaseModel):
    available: bool
    account_number: str | None = None
    manager_id: str | None = None
    error: str | None = None
    holdings: list[RobinhoodHoldingRead] = Field(default_factory=list)
    portfolio_equity: float | None = None
    holdings_market_value: float | None = None
    positions_market_value: float | None = None
    profile_market_value: float | None = None
    stocks_plus_cash: float | None = None
    cash: float | None = None
    total_market_value: float | None = None
    total_unrealized_pnl: float | None = None

    @computed_field  # type: ignore[prop-decorator]
    @property
    def account_balance(self) -> float | None:
        """Total account value (equities + cash) from Robinhood."""
        return self.stocks_plus_cash or self.portfolio_equity or self.total_market_value


class ChartPointRead(BaseModel):
    t: str
    v: float  # stocks_plus_cash (account balance)


class TradeChartAnnotationRead(BaseModel):
    trade_id: int
    t: str
    ticker: str
    action: str
    amount_usd: float
    status: str
    simulation: bool
    source: str = "parser"
    label: str


class PortfolioChartSummary(BaseModel):
    current_value: float
    period_start_value: float
    change_usd: float
    change_pct: float


class PortfolioChartResponse(BaseModel):
    range: str
    source: str
    window_start: str | None = None
    window_end: str | None = None
    summary: PortfolioChartSummary | None = None
    points: list[ChartPointRead]
    annotations: list[TradeChartAnnotationRead]
    session_open: str | None = None
    session_end: str | None = None


class WatchlistEntryRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    manager_id: str
    ticker: str
    conviction_score: float
    last_seen_at: datetime
    source_tweet_id: str | None
    watch_conviction: str


class DashboardSnapshot(BaseModel):
    health: HealthResponse
    pnl: PortfolioPnlResponse
    broker_holdings: BrokerHoldingsSnapshot
    recent_tweets: list[DashboardTweetRead]
    recent_trades: list[TradeRead]
    recognized_tickers: list[str]
    watchlist: list[WatchlistEntryRead] = Field(default_factory=list)
    worker_iteration_count: int
    worker_last_error: str | None = None
    active_manager: str | None = None
    managers: list[ManagerStateSnapshot] = Field(default_factory=list)
    daily_digest: DailyDigestRead | None = None
