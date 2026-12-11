"""Which newly ingested tweets are uncertain enough to ask the supervisor.

A tweet is uncertain when the parser held or dropped a trade candidate for low
confidence or ambiguity. Confident IGNORE (commentary, options language, a
watch) and later risk-check rejections (cooldown, market hours, cash) are not
uncertain — those are decisions the bot already made.
"""

from __future__ import annotations

from app.models.db_models import SignalAction
from app.models.schemas import TradeSignal

# Parser review reasons that mean "held", not "confidently ignored".
UNCERTAIN_REVIEW_REASONS = frozenset(
    {
        "trade_header_low_conf",
        "trade_header_bare_ticker",
        "swing_exit_unmatched",
        "stop_missing_price",
    }
)

# Non-header BUY/SELL whose confidence is under SIGNAL_NON_HEADER_MIN_CONFIDENCE
# and that did not reclassify as a watch. The stored action stays IGNORE so the
# bot does not trade it; candidate_action keeps what the parser almost did.
BELOW_NON_HEADER_CONFIDENCE = "below_non_header_confidence"

# Trade-header BUY/SELL under SIGNAL_TRADE_HEADER_REVIEW_CONFIDENCE. Recorded,
# not sent to the broker. The supervisor (or a person) confirms later.
HELD_FOR_SUPERVISOR = "held_for_supervisor"
TRADE_HEADER_LOW_CONF = "trade_header_low_conf"
TRADE_HEADER_BARE_TICKER = "trade_header_bare_ticker"
_HELD_REVIEW_REASONS = frozenset(
    {TRADE_HEADER_LOW_CONF, TRADE_HEADER_BARE_TICKER, "swing_exit_unmatched"}
)


def holds_for_supervisor(signal: TradeSignal) -> bool:
    """Low-confidence Trade-header BUY/SELL: escalate, do not auto-trade.

    This is the only behavior. There is no flag to turn auto-execution back on.
    """
    return (
        signal.needs_review
        and signal.review_reason in _HELD_REVIEW_REASONS
        and signal.action in {SignalAction.BUY, SignalAction.SELL}
    )


def is_uncertain_signal(signal: TradeSignal) -> bool:
    if signal.uncertain or signal.uncertain_reason:
        return True
    if signal.needs_review and signal.review_reason in UNCERTAIN_REVIEW_REASONS:
        return True
    return False


def _leg_action(signal: TradeSignal) -> str:
    action = signal.candidate_action or signal.action
    return action.value if isinstance(action, SignalAction) else str(action)


def _leg_confidence(signal: TradeSignal) -> float:
    if signal.candidate_confidence is not None:
        return float(signal.candidate_confidence)
    return float(signal.confidence)


def build_bot_parse(signals: list[TradeSignal]) -> dict:
    """One bot_parse object for an uncertain_tweet event.

    Required fields match the supervisor contract. ``legs`` is included so a
    multi-ticker tweet is not collapsed to a single guess. ``action`` is
    ``MIXED`` when the uncertain legs disagree.
    """
    legs: list[dict] = []
    for signal in signals:
        leg: dict = {
            "action": _leg_action(signal),
            "ticker": signal.ticker,
            "confidence": _leg_confidence(signal),
            "rejection_reason": signal.uncertain_reason or signal.review_reason,
        }
        if signal.portfolio_allocation_pct is not None:
            leg["allocation_pct"] = signal.portfolio_allocation_pct
        if signal.sell_fraction is not None:
            leg["sell_fraction"] = signal.sell_fraction
        legs.append(leg)

    actions = {leg["action"] for leg in legs}
    action = next(iter(actions)) if len(actions) == 1 else "MIXED"
    tickers = [leg["ticker"] for leg in legs if leg.get("ticker")]
    confidences = [leg["confidence"] for leg in legs] or [0.0]
    reasons = [leg["rejection_reason"] for leg in legs if leg.get("rejection_reason")]
    if not reasons:
        rejection_reason = None
    elif len(set(reasons)) == 1:
        rejection_reason = reasons[0]
    else:
        rejection_reason = ",".join(str(reason) for reason in reasons)

    payload: dict = {
        "action": action,
        "tickers": tickers,
        "confidence": min(confidences),
        "rejection_reason": rejection_reason,
        "legs": legs,
    }
    allocs = [leg["allocation_pct"] for leg in legs if "allocation_pct" in leg]
    fracs = [leg["sell_fraction"] for leg in legs if "sell_fraction" in leg]
    if len(allocs) == 1 and not fracs:
        payload["allocation_pct"] = allocs[0]
    if len(fracs) == 1 and not allocs:
        payload["sell_fraction"] = fracs[0]
    return payload
