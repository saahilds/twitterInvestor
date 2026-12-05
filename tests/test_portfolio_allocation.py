from app.parsing.portfolio_allocation import infer_portfolio_allocation_pct


def test_infer_weight_allocation() -> None:
    assert infer_portfolio_allocation_pct("i just entered $ADEA at a 5% weight") == 5.0


def test_infer_port_allocation() -> None:
    assert infer_portfolio_allocation_pct("added an addition 2% port in $AAOI") == 2.0


def test_infer_starting_position_allocation() -> None:
    text = "with the funds i am starting a 7% $QCOM position at $209.70"
    assert infer_portfolio_allocation_pct(text) == 7.0


def test_infer_adding_decimal_port() -> None:
    assert infer_portfolio_allocation_pct("Adding 2.1% port in $INTC") == 2.1
    assert infer_portfolio_allocation_pct("Also adding 3.8% port in $META") == 3.8


def test_infer_swapped_for_pct_in_ticker() -> None:
    assert infer_portfolio_allocation_pct("Swapped that for 3% in $SMTC at $104.00.") == 3.0
    assert infer_portfolio_allocation_pct("Put 2% into $COHR at $200.") == 2.0


def test_infer_with_pct_at_price() -> None:
    assert infer_portfolio_allocation_pct("Added $NFLX with a 3% position at $67.23") == 3.0
    assert infer_portfolio_allocation_pct("Added $UBER with 2% at $71.60") == 2.0
    assert infer_portfolio_allocation_pct("Added \n$HOOD\n 1% at $85.85.") == 1.0


def test_infer_upsize_from_to_uses_delta_not_destination() -> None:
    assert infer_portfolio_allocation_pct("Upsized $NFLX from 3% to 4% at $63.23") == 1.0
    assert infer_portfolio_allocation_pct("Upsized $UBER from 2% to 3% at $69.73") == 1.0
    # Trim language is not a buy allocation.
    assert infer_portfolio_allocation_pct("Trimmed $GOOGL from 10% to 8% at $193.47") is None


def test_infer_ignores_drawdown_at_level_without_dollar() -> None:
    assert (
        infer_portfolio_allocation_pct("Added $NFLX here — down 30% at 52-week lows") is None
    )


def test_infer_ignores_drawdown_at_dollar_price() -> None:
    assert infer_portfolio_allocation_pct("Added $NFLX here — down 30% at $52") is None


def test_infer_ignores_gain_at_dollar_price() -> None:
    assert infer_portfolio_allocation_pct("Added $NFLX here — up 30% at $52") is None


def test_infer_ignores_with_pct_conviction() -> None:
    assert infer_portfolio_allocation_pct("Added $NFLX with 30% conviction at the lows") is None


def test_infer_trim_from_to_does_not_block_later_buy_alloc() -> None:
    text = "Trimmed $GOOGL from 10% to 8% at $193.47. Added $HOOD with a 1% position at $85."
    assert infer_portfolio_allocation_pct(text) == 1.0


def test_infer_ignores_pct_off_highs() -> None:
    assert infer_portfolio_allocation_pct("$NVDA is 30% off highs") is None
