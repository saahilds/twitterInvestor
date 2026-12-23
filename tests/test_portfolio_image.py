from app.parsing.portfolio_image import is_portfolio_update, parse_portfolio_text

DEC_17 = """
Portfolio Update
SGOV 20.5%
AMZN 8.0%
META 6.0%
GOOGL 6.0%
NBIS 6.0%
BE 6.0%
RKLB 6.0%
COHR 4.5%
UBER 4.0%
NFLX 4.0%
PENG 4.0%
VRT 4.0%
SMTC 4.0%
MSFT 3.0%
SQQQ 2.0%
AMAT 2.0%
VICR 2.0%
SILC 2.0%
ADTN 2.0%
PANW (S) 1.0%
CRWD (S) 1.0%
ORCL 1.0%
LAES 1.0%
"""


def test_portfolio_update_header() -> None:
    assert is_portfolio_update("Portfolio update.  Top 5 gainers today:")
    assert not is_portfolio_update("Trade Hey guys, 1% in $LAES at $3.03.")


def test_parse_dec_17_table() -> None:
    parsed = parse_portfolio_text(DEC_17)
    by_ticker = {row.ticker: row for row in parsed.holdings}
    assert parsed.complete
    assert parsed.weight_sum == 100.0
    assert by_ticker["SGOV"].weight_pct == 20.5
    assert by_ticker["COHR"].weight_pct == 4.5
    assert by_ticker["PANW"].short
    assert by_ticker["CRWD"].short
    assert not by_ticker["ORCL"].short
    assert len(parsed.holdings) == 23


def test_parse_split_ocr_columns() -> None:
    text = """
    SGOV
    AMZN
    PANW
    (S)
    20.5%
    8.0%
    1.0%
    """
    parsed = parse_portfolio_text(text)
    assert [row.ticker for row in parsed.holdings] == ["SGOV", "AMZN", "PANW"]
    assert parsed.holdings[2].short
    assert parsed.weight_sum == 29.5
    assert not parsed.complete


def test_commentary_without_a_table_is_empty() -> None:
    parsed = parse_portfolio_text("Looking at my portfolio, I feel very well positioned.")
    assert parsed.holdings == []
    assert not parsed.complete
