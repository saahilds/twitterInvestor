from app.parsing.stated_fill import extract_recap_entry_price, extract_stated_fill_price


def test_buy_fill_is_ticker_local() -> None:
    text = "Trade Hey guys, 1% in $LAES at $3.03. Same as my other names."
    assert extract_stated_fill_price(text, "LAES") == 3.03


def test_fill_price_can_sit_on_the_next_line() -> None:
    text = "Trade\nHey guys,\nTrimmed  $RKLB\nfrom 6% to 5% at $59.48."
    assert extract_stated_fill_price(text, "RKLB") == 59.48


def test_multi_leg_prices_do_not_bleed() -> None:
    text = (
        "Trade Hey guys, Grabbed a tiny starter in $ADTN here with 1% at $5.80. "
        "Also upsized $SILC to 2% at $44.55."
    )
    assert extract_stated_fill_price(text, "ADTN") == 5.80
    assert extract_stated_fill_price(text, "SILC") == 44.55


def test_sell_does_not_inherit_other_ticker_price() -> None:
    text = "Trade Hey guys, Sold $LITE Swapped for 5% $COHR at $223.58."
    assert extract_stated_fill_price(text, "LITE") is None
    assert extract_stated_fill_price(text, "COHR") == 223.58


def test_trim_fill_and_recap_entry() -> None:
    text = (
        "Trade Hey guys, Trimmed $RKLB from 6% to 5% at $59.48. "
        "Selling the shares I bought 2 days ago at $52.42 for a 14% gain."
    )
    assert extract_stated_fill_price(text, "RKLB") == 59.48
    assert extract_recap_entry_price(text, "RKLB") == 52.42


def test_missing_price_stays_blank() -> None:
    text = "Trade Hey guys, Cutting $ASTS and $KRKNF here. Sticking to my plan."
    assert extract_stated_fill_price(text, "ASTS") is None
    assert extract_stated_fill_price(text, "KRKNF") is None


def test_comma_and_filled_at_prices() -> None:
    assert extract_stated_fill_price(
        "Trade Opening a 7% position in $MU here at $1,065.33",
        "MU",
    ) == 1065.33
    assert extract_stated_fill_price(
        "Trade Adding 1% in $COHR ahead of earnings here. Filled at $192.87",
        "COHR",
    ) == 192.87


def test_buy_skips_last_week_trim_price() -> None:
    text = (
        "Trade\nHey guys, added some\n$BE\nhere\n\nI trimmed at $210 and $220 last week.\n\n"
        "Upsizing here from 5% to 6% at $194.65\n\nTrimmed the run last week and get to add back."
    )
    assert extract_stated_fill_price(text, "BE", action="BUY") == 194.65


def test_repeated_ticker_keeps_later_fill_price() -> None:
    text = (
        "Trade Trimming a tiny bit here to lower my exposure to $NBIS. "
        "Trimmed $NBIS from 13% to 10% at $116.23. Upsized $BE from 4% to 7% at $191.49."
    )
    assert extract_stated_fill_price(text, "NBIS", action="SELL") == 116.23
    assert extract_stated_fill_price(text, "BE", action="BUY") == 191.49


def test_price_after_newline_before_repeat_cashtag() -> None:
    text = "Trade Adding some $AAOI here at $111.21. $AAOI was a 3% position."
    assert extract_stated_fill_price(text, "AAOI", action="BUY") == 111.21


def test_stop_price_is_not_treated_as_a_fill() -> None:
    text = "Trade Hey guys $COHR stop loss set at $224.50"
    assert extract_stated_fill_price(text, "COHR") is None


def test_watch_mention_does_not_steal_starter_price() -> None:
    text = (
        "Trade What’s up guys, Taking a starter position here in $VRT with 2% at $250.42 "
        "Keeping it small as I am also looking into $AAON and $MOD"
    )
    assert extract_stated_fill_price(text, "VRT") == 250.42
    assert extract_stated_fill_price(text, "AAON") is None
    assert extract_stated_fill_price(text, "MOD") is None
