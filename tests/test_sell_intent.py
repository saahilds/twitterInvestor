from app.parsing.sell_intent import is_affirmative_sell_intent, is_past_sell_context_only


def test_affirmative_sold_all() -> None:
    assert is_affirmative_sell_intent("All In Update\n\nSold all $ASTS and took the L.")


def test_rejects_future_tense_sell() -> None:
    text = "Will possibly look to sell today depending on price, I think it is close to bottomed out $ASTS"
    assert not is_affirmative_sell_intent(text)


def test_accepts_preemptive_sell() -> None:
    text = "Going to sell before end of day and take losses on $ASTS"
    assert is_affirmative_sell_intent(text)


def test_rejects_historical_recap_with_watch() -> None:
    text = (
        "I covered $KRKNF at $3 and eventually sold at $7.\n"
        "But at $4.40.\n"
        "It is starting to look attractive again."
    )
    assert not is_affirmative_sell_intent(text)


def test_rejects_people_sell_commentary() -> None:
    text = "$ASTS down 8% today as people sell the launch news."
    assert not is_affirmative_sell_intent(text)


def test_rejects_corporate_thesis_sold_language() -> None:
    assert not is_affirmative_sell_intent(
        "$FPS booked more than they sold all year, and the book to bill went up to 3.3x."
    )
    assert not is_affirmative_sell_intent("Revenue grew; they sold $1.5B of product last year $FPS")


def test_rejects_prior_sell_cash_recap() -> None:
    assert not is_affirmative_sell_intent(
        "upsizing here with my cash from the $NVDA sell yesterday. Upsized $NFLX."
    )
    assert not is_affirmative_sell_intent(
        "Despite my sell at around these prices a few weeks ago, I added $FPS."
    )


def test_past_sell_context_only_funding_cashtag() -> None:
    text = (
        "upsizing here with my cash from the $NVDA sell yesterday.\n"
        "Upsized $NFLX from 3% to 4%."
    )
    assert is_past_sell_context_only("NVDA", text)
    assert not is_past_sell_context_only("NFLX", text)
    assert not is_past_sell_context_only("NVDA", "Sold $NVDA at $180.")


def test_rejects_havent_sold_commentary() -> None:
    text = "For anyone asking about $HLIT. I haven't sold a single share, nothing within the thesis has changed."
    assert not is_affirmative_sell_intent(text)


def test_rejects_future_tense_trim() -> None:
    text = "Digging into margin here so will look to trim somewhere else today."
    assert not is_affirmative_sell_intent(text)


def test_accepts_trimmed() -> None:
    assert is_affirmative_sell_intent("trimmed META today")


def test_accepts_downsized() -> None:
    assert is_affirmative_sell_intent("Downsized $NVDA after the run.")
    assert is_affirmative_sell_intent("downsizing $AMD today")


def test_accepts_cutting() -> None:
    assert is_affirmative_sell_intent("Cutting $ASTS and $KRKNF here.")


def test_accepts_freeing_up_cash() -> None:
    assert is_affirmative_sell_intent("Sticking to my plan and freeing up cash.")


def test_accepts_taking_the_l() -> None:
    assert is_affirmative_sell_intent("Taking the L on $ALAB at $200.50.")
    assert is_affirmative_sell_intent("Took the L on $ASTS.")
    assert is_affirmative_sell_intent("Take the L here on $KRKNF.")
