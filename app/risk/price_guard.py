from __future__ import annotations

from dataclasses import dataclass

BUY_CHASE_PCT = 0.02
SELL_DROP_PCT = 0.03


@dataclass(frozen=True, slots=True)
class PriceGuardDecision:
    allowed: bool
    reason: str | None = None


def buy_price_decision(*, ask: float | None, stated_price: float | None) -> PriceGuardDecision:
    """Hold a buy when the ask is more than 2% above CK's stated buy price."""
    if stated_price is None or stated_price <= 0:
        return PriceGuardDecision(True)
    if ask is None or ask <= 0:
        return PriceGuardDecision(False, "price_quote_unavailable")
    if ask > stated_price * (1.0 + BUY_CHASE_PCT):
        return PriceGuardDecision(False, "buy_chase_above_stated")
    return PriceGuardDecision(True)


def sell_price_decision(
    *,
    bid: float | None,
    stated_price: float | None,
    average_cost: float | None,
) -> PriceGuardDecision:
    """Allow a de-risk sell unless the bid is a bad drop and the sale is not profitable.

    A bid within 3% of CK's stated sell price can still go out, even at a loss.
    A bid more than 3% below that price sells only when it is above our average
    cost for the shares being sold.
    """
    if stated_price is None or stated_price <= 0:
        return PriceGuardDecision(True)
    if bid is None or bid <= 0:
        return PriceGuardDecision(False, "price_quote_unavailable")
    floor = stated_price * (1.0 - SELL_DROP_PCT)
    if bid + 1e-9 >= floor:
        return PriceGuardDecision(True)
    if average_cost is not None and average_cost > 0 and bid > average_cost:
        return PriceGuardDecision(True)
    return PriceGuardDecision(False, "sell_drop_not_profitable")
