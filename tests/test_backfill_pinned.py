from __future__ import annotations

from datetime import datetime, timezone

import pytest
from playwright.async_api import async_playwright

from app.ingestion.clients import (
    PlaywrightTwitterClient,
    TweetData,
    _EXTRACT_ARTICLE_ROWS_JS,
    _has_parseable_x_datetime,
    _row_is_pinned,
    chronological_timeline_tweets,
    oldest_chronological_posted_at,
)


SINCE = datetime(2026, 12, 23, 15, 0, tzinfo=timezone.utc)


def _tweet(tweet_id: str, posted_at: datetime) -> TweetData:
    return TweetData(
        tweet_id=tweet_id,
        text=f"tweet {tweet_id}",
        posted_at=posted_at,
        is_reply=False,
        is_retweet=False,
        url=f"https://x.com/CKCapitalxx/status/{tweet_id}",
    )


def _row(
    tweet_id: str,
    posted_at: str | None,
    *,
    pinned: bool = False,
    retweet: bool = False,
) -> dict:
    return {
        "href": f"/CKCapitalxx/status/{tweet_id}",
        "datetime": posted_at,
        "text": f"tweet {tweet_id}",
        "isReply": False,
        "isRetweet": retweet,
        "isPinned": pinned,
        "media": [],
    }


class TimelinePage:
    def __init__(self) -> None:
        self.scrolls = 0

    async def evaluate(self, _script: str) -> None:
        self.scrolls += 1

    async def wait_for_timeout(self, _ms: int) -> None:
        return None


class ScriptedTimelineClient(PlaywrightTwitterClient):
    def __init__(self, screens: list[list[dict]]) -> None:
        super().__init__(require_login=False)
        self.screens = screens
        self.extract_calls = 0

    async def _extract_profile_rows(self, page: TimelinePage) -> list[dict]:
        index = min(page.scrolls, len(self.screens) - 1)
        self.extract_calls += 1
        return self.screens[index]


def _article_html(
    tweet_id: str,
    posted_at: str | None,
    *,
    text: str,
    social: str | None = None,
    pin_icon: bool = False,
    quote_id: str | None = None,
    quote_social: str | None = None,
    quote_posted_at: str | None = None,
    leading_label: str | None = None,
) -> str:
    social_html = ""
    if social:
        social_html = f'<div data-testid="socialContext"><span>{social}</span></div>'
    elif pin_icon:
        social_html = '<div><svg data-icon="icon-pin-fill"></svg></div>'
    elif leading_label:
        social_html = f"<div>{leading_label}</div>"

    time_html = (
        f'<a href="/CKCapitalxx/status/{tweet_id}"><time datetime="{posted_at}">t</time></a>'
        if posted_at
        else f'<a href="/CKCapitalxx/status/{tweet_id}">permalink</a>'
    )
    quote_html = ""
    if quote_id:
        quote_social_html = (
            f'<div data-testid="socialContext"><span>{quote_social}</span></div>'
            if quote_social
            else ""
        )
        quote_time = quote_posted_at or "2026-01-01T00:00:00.000Z"
        quote_html = f"""
        <div data-testid="quoteTweet">
          {quote_social_html}
          <a href="/other/status/{quote_id}"><time datetime="{quote_time}">q</time></a>
          <div data-testid="tweetText">quoted text</div>
        </div>
        """
    return f"""
    <article data-testid="tweet">
      {social_html}
      {quote_html}
      <div data-testid="User-Name">CK Capital @CKCapitalxx</div>
      {time_html}
      <div data-testid="tweetText">{text}</div>
    </article>
    """


async def _extract_articles(html: str) -> list[dict]:
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(channel="chrome", headless=True)
        try:
            page = await browser.new_page()
            await page.set_content(f"<html><body>{html}</body></html>")
            rows = await page.eval_on_selector_all("article", _EXTRACT_ARTICLE_ROWS_JS)
        finally:
            await browser.close()
    assert isinstance(rows, list)
    return [row for row in rows if isinstance(row, dict)]


def test_row_is_pinned_reads_dom_flag() -> None:
    assert _row_is_pinned({"isPinned": True})
    assert not _row_is_pinned({"isPinned": False})
    assert not _row_is_pinned({})


def test_parseable_x_datetime() -> None:
    assert _has_parseable_x_datetime("2026-05-28T15:06:19.000Z")
    assert not _has_parseable_x_datetime(None)
    assert not _has_parseable_x_datetime("")
    assert not _has_parseable_x_datetime("not-a-real-date")


def test_oldest_chronological_ignores_pinned_tweet_older_than_since() -> None:
    tweets = [
        _tweet("pinned", datetime(2026, 5, 28, 15, 6, 19, tzinfo=timezone.utc)),
        _tweet("new-1", datetime(2026, 12, 28, 18, 18, tzinfo=timezone.utc)),
        _tweet("new-2", datetime(2026, 12, 28, 17, 0, tzinfo=timezone.utc)),
        _tweet("new-3", datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc)),
    ]

    oldest = oldest_chronological_posted_at(tweets, pinned_ids={"pinned"})

    assert oldest == datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc)
    assert oldest > SINCE


def test_oldest_chronological_ignores_unlabeled_out_of_order_head() -> None:
    tweets = [
        _tweet("pinned", datetime(2026, 5, 28, 15, 6, 19, tzinfo=timezone.utc)),
        _tweet("new-1", datetime(2026, 12, 28, 18, 18, tzinfo=timezone.utc)),
        _tweet("new-2", datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc)),
    ]

    oldest = oldest_chronological_posted_at(tweets)

    assert oldest == datetime(2026, 12, 27, 12, 0, tzinfo=timezone.utc)


def test_oldest_chronological_stops_on_normal_timeline() -> None:
    tweets = [
        _tweet("a", datetime(2026, 12, 24, 10, 0, tzinfo=timezone.utc)),
        _tweet("b", datetime(2026, 12, 23, 16, 0, tzinfo=timezone.utc)),
        _tweet("c", datetime(2026, 12, 22, 9, 0, tzinfo=timezone.utc)),
    ]

    oldest = oldest_chronological_posted_at(tweets)

    assert oldest == datetime(2026, 12, 22, 9, 0, tzinfo=timezone.utc)
    assert oldest < SINCE


def test_oldest_chronological_returns_none_when_only_pinned_tweet_is_visible() -> None:
    tweets = [_tweet("pinned", datetime(2026, 5, 28, 15, 6, 19, tzinfo=timezone.utc))]

    assert oldest_chronological_posted_at(tweets, pinned_ids={"pinned"}) is None
    assert chronological_timeline_tweets(tweets, pinned_ids={"pinned"}) == []


def test_chronological_keeps_older_tweets_that_appear_after_newer_ones() -> None:
    tweets = [
        _tweet("newer", datetime(2026, 12, 28, 18, 18, tzinfo=timezone.utc)),
        _tweet("older", datetime(2026, 12, 22, 9, 0, tzinfo=timezone.utc)),
    ]

    assert [tweet.tweet_id for tweet in chronological_timeline_tweets(tweets)] == [
        "newer",
        "older",
    ]


@pytest.mark.asyncio
async def test_extract_marks_socialcontext_pinned_and_ignores_retweets() -> None:
    rows = await _extract_articles(
        _article_html(
            "100",
            "2026-05-28T15:06:19.000Z",
            text="pinned post",
            social="Pinned",
        )
        + _article_html(
            "401",
            "2026-12-28T18:18:00.000Z",
            text="regular post",
            social="CK Capital reposted",
        )
    )

    assert rows[0]["isPinned"] is True
    assert rows[0]["href"] == "/CKCapitalxx/status/100"
    assert rows[1]["isPinned"] is False
    assert rows[1]["isRetweet"] is False


@pytest.mark.asyncio
async def test_extract_detects_pin_icon_and_leading_pinned_label() -> None:
    rows = await _extract_articles(
        _article_html(
            "100",
            "2026-05-28T15:06:19.000Z",
            text="icon pin",
            pin_icon=True,
        )
        + _article_html(
            "101",
            "2026-05-28T15:06:19.000Z",
            text="label pin",
            leading_label="Pinned",
        )
    )

    assert rows[0]["isPinned"] is True
    assert rows[1]["isPinned"] is True


@pytest.mark.asyncio
async def test_extract_ignores_quoted_tweet_pin_label_and_uses_outer_permalink() -> None:
    rows = await _extract_articles(
        _article_html(
            "401",
            "2026-12-28T18:18:00.000Z",
            text="quoting an old pin",
            quote_id="100",
            quote_social="Pinned",
            quote_posted_at="2026-05-28T15:06:19.000Z",
        )
    )

    assert len(rows) == 1
    assert rows[0]["isPinned"] is False
    assert rows[0]["href"] == "/CKCapitalxx/status/401"
    assert rows[0]["datetime"] == "2026-12-28T18:18:00.000Z"
    assert rows[0]["text"] == "quoting an old pin"


@pytest.mark.asyncio
async def test_extract_keeps_pinned_quote_tweet_on_outer_status() -> None:
    rows = await _extract_articles(
        _article_html(
            "100",
            "2026-05-28T15:06:19.000Z",
            text="pinned quote",
            social="Pinned",
            quote_id="999",
            quote_posted_at="2026-12-01T00:00:00.000Z",
        )
    )

    assert rows[0]["isPinned"] is True
    assert rows[0]["href"] == "/CKCapitalxx/status/100"
    assert rows[0]["datetime"] == "2026-05-28T15:06:19.000Z"


@pytest.mark.asyncio
async def test_extract_handles_missing_timestamp() -> None:
    rows = await _extract_articles(
        _article_html("401", None, text="subscriber-only placeholder")
    )

    assert rows[0]["href"] == "/CKCapitalxx/status/401"
    assert rows[0]["datetime"] is None
    assert rows[0]["isPinned"] is False
    assert not _has_parseable_x_datetime(rows[0]["datetime"])


async def test_backfill_scroll_continues_past_old_pinned_tweet() -> None:
    client = ScriptedTimelineClient(
        [
            [
                _row("100", "2026-05-28T15:06:19.000Z", pinned=True),
                _row("401", "2026-12-28T18:18:00.000Z"),
                _row("402", "2026-12-28T12:00:00.000Z"),
                _row("403", "2026-12-27T09:00:00.000Z"),
            ],
            [
                _row("403", "2026-12-27T09:00:00.000Z"),
                _row("404", "2026-12-25T11:00:00.000Z"),
                _row("405", "2026-12-24T08:00:00.000Z"),
            ],
            [
                _row("405", "2026-12-24T08:00:00.000Z"),
                _row("406", "2026-12-23T16:00:00.000Z"),
                _row("407", "2026-12-22T10:00:00.000Z"),
            ],
        ]
    )
    page = TimelinePage()

    collected = await client._scroll_collect_tweets(
        page=page,
        since_utc=SINCE,
        max_scrolls=40,
        scroll_pause_ms=0,
    )

    assert page.scrolls == 2
    assert set(collected) == {"100", "401", "402", "403", "404", "405", "406", "407"}
    kept = [tweet for tweet in collected.values() if tweet.posted_at >= SINCE]
    assert {tweet.tweet_id for tweet in kept} == {"401", "402", "403", "404", "405", "406"}
    ordered = sorted(kept, key=lambda tweet: tweet.posted_at)
    assert [tweet.tweet_id for tweet in ordered] == ["406", "405", "404", "403", "402", "401"]


async def test_backfill_scroll_continues_when_pinned_label_is_missing() -> None:
    client = ScriptedTimelineClient(
        [
            [
                _row("100", "2026-05-28T15:06:19.000Z", pinned=False),
                _row("401", "2026-12-28T18:18:00.000Z"),
                _row("402", "2026-12-27T09:00:00.000Z"),
            ],
            [
                _row("402", "2026-12-27T09:00:00.000Z"),
                _row("403", "2026-12-23T16:00:00.000Z"),
                _row("404", "2026-12-22T10:00:00.000Z"),
            ],
        ]
    )
    page = TimelinePage()

    collected = await client._scroll_collect_tweets(
        page=page,
        since_utc=SINCE,
        max_scrolls=40,
        scroll_pause_ms=0,
    )

    assert page.scrolls == 1
    assert "404" in collected
    assert collected["404"].posted_at < SINCE


async def test_backfill_scroll_continues_when_first_screen_is_only_pinned() -> None:
    client = ScriptedTimelineClient(
        [
            [_row("100", "2026-05-28T15:06:19.000Z", pinned=True)],
            [
                _row("100", "2026-05-28T15:06:19.000Z", pinned=True),
                _row("401", "2026-12-28T18:18:00.000Z"),
                _row("402", "2026-12-22T10:00:00.000Z"),
            ],
        ]
    )
    page = TimelinePage()

    collected = await client._scroll_collect_tweets(
        page=page,
        since_utc=SINCE,
        max_scrolls=40,
        scroll_pause_ms=0,
    )

    assert page.scrolls == 1
    assert set(collected) == {"100", "401", "402"}


async def test_backfill_scroll_continues_when_unlabeled_pin_is_alone_on_first_screen() -> None:
    client = ScriptedTimelineClient(
        [
            [_row("100", "2026-05-28T15:06:19.000Z", pinned=False)],
            [
                _row("401", "2026-12-28T18:18:00.000Z"),
                _row("402", "2026-12-22T10:00:00.000Z"),
            ],
        ]
    )
    page = TimelinePage()

    collected = await client._scroll_collect_tweets(
        page=page,
        since_utc=SINCE,
        max_scrolls=40,
        scroll_pause_ms=0,
    )

    assert "401" in collected
    assert "402" in collected
    assert page.scrolls >= 1


async def test_backfill_scroll_stops_on_normal_chronological_boundary() -> None:
    client = ScriptedTimelineClient(
        [
            [
                _row("501", "2026-12-28T18:18:00.000Z"),
                _row("502", "2026-12-26T12:00:00.000Z"),
                _row("503", "2026-12-24T08:00:00.000Z"),
            ],
            [
                _row("503", "2026-12-24T08:00:00.000Z"),
                _row("504", "2026-12-23T16:00:00.000Z"),
                _row("505", "2026-12-22T10:00:00.000Z"),
            ],
            [
                _row("506", "2026-12-20T10:00:00.000Z"),
            ],
        ]
    )
    page = TimelinePage()

    collected = await client._scroll_collect_tweets(
        page=page,
        since_utc=SINCE,
        max_scrolls=40,
        scroll_pause_ms=0,
    )

    assert page.scrolls == 1
    assert set(collected) == {"501", "502", "503", "504", "505"}
    assert "506" not in collected


async def test_backfill_scroll_respects_max_scrolls_when_only_pinned_tweets_exist() -> None:
    client = ScriptedTimelineClient(
        [[_row("100", "2026-05-28T15:06:19.000Z", pinned=True)]]
    )
    page = TimelinePage()

    collected = await client._scroll_collect_tweets(
        page=page,
        since_utc=SINCE,
        max_scrolls=2,
        scroll_pause_ms=0,
    )

    assert set(collected) == {"100"}
    assert page.scrolls == 2
    assert client.extract_calls == 3


async def test_backfill_scroll_stops_after_no_new_tweets() -> None:
    client = ScriptedTimelineClient(
        [
            [
                _row("401", "2026-12-28T18:18:00.000Z"),
                _row("402", "2026-12-27T09:00:00.000Z"),
            ]
        ]
    )
    page = TimelinePage()

    collected = await client._scroll_collect_tweets(
        page=page,
        since_utc=SINCE,
        max_scrolls=40,
        scroll_pause_ms=0,
    )

    assert set(collected) == {"401", "402"}
    assert page.scrolls == 3
    assert client.extract_calls == 4


async def test_backfill_scroll_ignores_malformed_timestamp_for_since_boundary() -> None:
    client = ScriptedTimelineClient(
        [
            [
                _row("100", "not-a-real-date", pinned=True),
                _row("401", "2026-12-28T18:18:00.000Z"),
                _row("402", "2026-12-27T09:00:00.000Z"),
            ],
            [
                _row("402", "2026-12-27T09:00:00.000Z"),
                _row("403", "2026-12-22T10:00:00.000Z"),
            ],
        ]
    )
    page = TimelinePage()

    collected = await client._scroll_collect_tweets(
        page=page,
        since_utc=SINCE,
        max_scrolls=40,
        scroll_pause_ms=0,
    )

    assert page.scrolls == 1
    assert "403" in collected


async def test_live_poll_max_scrolls_zero_still_collects_first_screen_with_pin() -> None:
    client = ScriptedTimelineClient(
        [
            [
                _row("100", "2026-05-28T15:06:19.000Z", pinned=True),
                _row("401", "2026-12-28T18:18:00.000Z"),
                _row("402", "2026-12-28T12:00:00.000Z"),
            ]
        ]
    )
    page = TimelinePage()

    collected = await client._scroll_collect_tweets(
        page=page,
        since_utc=datetime(1970, 1, 1, tzinfo=timezone.utc),
        max_scrolls=0,
        scroll_pause_ms=0,
    )

    assert page.scrolls == 0
    newest = sorted(collected.values(), key=lambda tweet: tweet.posted_at)[-2:]
    assert [tweet.tweet_id for tweet in newest] == ["402", "401"]
