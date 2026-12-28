from __future__ import annotations

from datetime import datetime, timezone

from app.ingestion.clients import (
    PlaywrightTwitterClient,
    TweetData,
    _row_is_pinned,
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
    posted_at: str,
    *,
    pinned: bool = False,
) -> dict:
    return {
        "href": f"/CKCapitalxx/status/{tweet_id}",
        "datetime": posted_at,
        "text": f"tweet {tweet_id}",
        "isReply": False,
        "isRetweet": False,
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


def test_row_is_pinned_reads_dom_flag() -> None:
    assert _row_is_pinned({"isPinned": True})
    assert not _row_is_pinned({"isPinned": False})
    assert not _row_is_pinned({})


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
