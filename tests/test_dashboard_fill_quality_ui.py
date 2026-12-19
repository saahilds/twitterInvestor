from pathlib import Path

DASHBOARD = Path(__file__).resolve().parents[1] / "app" / "api" / "dashboard.html"


def test_fill_quality_sits_between_chart_and_digest() -> None:
    html = DASHBOARD.read_text(encoding="utf-8")
    chart = html.find('aria-label="Robinhood account"')
    fills = html.find('aria-label="Fill quality"')
    digest = html.find('aria-label="Daily digest"')
    assert chart != -1
    assert fills != -1
    assert digest != -1
    assert chart < fills < digest
    assert "/dashboard/fill-quality" in html
    assert "CK fill" in html
    assert "Our fill" in html
    assert 'id="fillQualityPanel"' in html
    assert 'id="fillQualityToggle"' in html
    assert "FILL_QUALITY_PREVIEW = 5" in html
    assert "Show 5 most recent" in html
    assert "newestFillQualityRows" in html
    assert "Our P&amp;L" in html
    assert "CK return" in html
    assert "Trading day" in html
    assert 'let fillRangePreset = "1d"' in html
    assert "summarizeFillQuality" in html
    assert 'id="fillQualityFoot"' in html
    assert 'id="fillQualityTotals"' in html
    assert "fill-quality-toolbar" in html
    assert "fill-quality-range" in html
    assert 'grid-template-columns: max-content repeat(3, minmax(0, 1fr))' in html
    assert ".table-toolbar.fill-quality-toolbar" in html
    assert 'ourBits.map((bit) => `<div>${bit}</div>`)' in html
