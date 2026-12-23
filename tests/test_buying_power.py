from app.execution.buying_power import cash_available_from_account_profile


def test_cash_available_prefers_cash_over_buying_power() -> None:
    amount = cash_available_from_account_profile(
        {
            "cash": "25.50",
            "buying_power": "500.00",
        }
    )
    assert amount == 25.5


def test_cash_available_ignores_buying_power_when_cash_missing() -> None:
    amount = cash_available_from_account_profile({"buying_power": "500.00"})
    assert amount is None


def test_cash_available_uses_portfolio_cash_when_sale_proceeds_are_unsettled() -> None:
    amount = cash_available_from_account_profile(
        {
            "cash": "151.21",
            "portfolio_cash": "1090.25",
            "cash_available_for_withdrawal": "151.21",
            "buying_power": "7110.33",
        }
    )
    assert amount == 1090.25


def test_cash_available_keeps_settled_cash_when_it_is_higher() -> None:
    amount = cash_available_from_account_profile(
        {
            "cash": "200.00",
            "portfolio_cash": "150.00",
            "buying_power": "900.00",
        }
    )
    assert amount == 200.00
