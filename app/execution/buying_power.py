from __future__ import annotations


def parse_money(value: object, *, allow_zero: bool = True) -> float | None:
    if value is None:
        return None
    try:
        amount = float(value)
    except (TypeError, ValueError):
        return None
    if allow_zero:
        return amount if amount >= 0 else None
    return amount if amount > 0 else None


def parse_cash_amount(value: object) -> float | None:
    return parse_money(value, allow_zero=False)


def cash_available_from_account_profile(profile: dict) -> float | None:
    """Return spendable cash only — never buying_power (margin).

    Robinhood ``cash`` is settled cash. ``portfolio_cash`` also includes
    unsettled sale proceeds that can already buy stock. Use the larger of
    those two so a same-day sale can fund a buy, and never read
    ``buying_power``.
    """
    if not isinstance(profile, dict):
        return None

    cash = parse_cash_amount(profile.get("cash"))
    portfolio_cash = parse_cash_amount(profile.get("portfolio_cash"))
    spendable = [amount for amount in (cash, portfolio_cash) if amount is not None]
    if spendable:
        return max(spendable)
    return parse_cash_amount(profile.get("cash_available_for_withdrawal"))


def fetch_robinhood_cash_available_usd(account_number: str | None = None) -> float | None:
    try:
        from robin_stocks import robinhood as rh
    except Exception:
        return None

    profile = rh.profiles.load_account_profile(account_number=account_number)
    if isinstance(profile, list) and profile:
        profile = profile[0]
    return cash_available_from_account_profile(profile if isinstance(profile, dict) else {})
