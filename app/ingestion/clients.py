from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timezone
import logging
from pathlib import Path
import re
import time
from typing import Awaitable, Callable, Protocol, TypeVar

try:
    from playwright.async_api import TimeoutError as PlaywrightTimeoutError
    from playwright.async_api import BrowserContext, Page, Playwright
    from playwright.async_api import async_playwright
except Exception:  # pragma: no cover - runtime environment dependent
    PlaywrightTimeoutError = None
    BrowserContext = None  # type: ignore[assignment]
    Page = None  # type: ignore[assignment]
    Playwright = None  # type: ignore[assignment]
    async_playwright = None

_T = TypeVar("_T")


@dataclass(slots=True)
class TweetData:
    tweet_id: str
    text: str
    posted_at: datetime
    is_reply: bool
    is_retweet: bool
    url: str | None = None
    text_truncated: bool = False
    media_urls: list[str] = field(default_factory=list)


_EXTRACT_ARTICLE_ROWS_JS = r"""(articles) => {
  return articles.map((article) => {
    const quoteRoot = article.querySelector('[data-testid="quoteTweet"]');
    const inQuote = (node) => Boolean(quoteRoot && node && quoteRoot.contains(node));
    const timeNode = [...article.querySelectorAll('time')].find((node) => !inQuote(node)) || null;
    const permalink = timeNode ? timeNode.closest('a[href*="/status/"]') : null;
    const linkNode = permalink
      || [...article.querySelectorAll('a[href*="/status/"]')].find((node) => !inQuote(node))
      || null;
    const tweetTextNode = [...article.querySelectorAll('[data-testid="tweetText"]')]
      .find((node) => !inQuote(node)) || null;
    const text = tweetTextNode ? tweetTextNode.innerText : article.innerText;
    const media = [...article.querySelectorAll('img')]
      .map((img) => img.getAttribute('src') || '')
      .filter((src) => src.includes('pbs.twimg.com/media'));
    const socialNodes = [...article.querySelectorAll('[data-testid="socialContext"]')]
      .filter((node) => !inQuote(node));
    const socialText = socialNodes.map((node) => node.innerText || '').join(' ');
    const pinIcon = [...article.querySelectorAll('svg')].some((svg) => {
      if (inQuote(svg)) return false;
      const icon = `${svg.getAttribute('data-icon') || ''} ${svg.getAttribute('data-testid') || ''}`;
      return /icon-pin/i.test(icon);
    });
    const leadingSource = quoteRoot
      ? (article.innerText || '').replace(quoteRoot.innerText || '', '')
      : (article.innerText || '');
    const leadingLine = (leadingSource.split('\n').find((line) => line.trim()) || '');
    const isPinned = /\bpinned\b/i.test(socialText) || pinIcon || /^\s*pinned\b/i.test(leadingLine);
    return {
      href: linkNode ? linkNode.getAttribute('href') : null,
      datetime: timeNode ? timeNode.getAttribute('datetime') : null,
      text: text || '',
      isReply: article.innerText.includes('Replying to'),
      isRetweet: article.innerText.includes('Reposted'),
      isPinned: isPinned,
      media: media,
    };
  });
}"""


class TwitterClient(Protocol):
    async def fetch_recent_tweets(self, account: str, limit: int = 20) -> list[TweetData]:
        """Fetch most recent tweets for a single account."""

    async def fetch_tweets_since(
        self,
        account: str,
        since: datetime,
        max_scrolls: int = 150,
        scroll_pause_ms: int = 1500,
    ) -> list[TweetData]:
        """Fetch tweets posted on or after ``since`` by scrolling the profile timeline."""


class PlaywrightTwitterClient:
    """Playwright-backed X profile reader using persistent browser profile."""

    status_href_pattern = re.compile(r"/status/(\d+)")

    def __init__(
        self,
        timeout_ms: int = 45_000,
        profile_load_retries: int = 3,
        headless: bool = False,
        user_data_dir: str = ".playwright/x-profile",
        channel: str = "chrome",
        cdp_url: str | None = None,
        require_login: bool = True,
        login_timeout_seconds: int = 300,
        poll_timeout_seconds: float = 600,
        backfill_max_scrolls: int = 150,
        backfill_scroll_pause_ms: int = 1500,
        logger: logging.Logger | None = None,
    ) -> None:
        self.timeout_ms = timeout_ms
        self.profile_load_retries = max(1, profile_load_retries)
        self.headless = headless
        self.user_data_dir = user_data_dir
        self.channel = channel
        self.cdp_url = cdp_url.strip() if cdp_url else None
        self.require_login = require_login
        self.login_timeout_seconds = login_timeout_seconds
        self.poll_timeout_seconds = poll_timeout_seconds
        self.backfill_max_scrolls = backfill_max_scrolls
        self.backfill_scroll_pause_ms = backfill_scroll_pause_ms
        self.logger = logger or logging.getLogger("trading_bot")

        self._playwright: Playwright | None = None
        self._browser = None
        self._context: BrowserContext | None = None
        self._page: Page | None = None
        self._attached_via_cdp = False
        self._login_checked = False
        self._lock = asyncio.Lock()
        self._heavy_resources_blocked = False
        self._full_text_cache: dict[str, str] = {}

    async def park(self) -> None:
        """Point the attached tab at about:blank so X's scripts stop running."""
        if async_playwright is None:
            return
        async with self._lock:
            try:
                page = await self._ensure_page()
            except Exception:
                return
            try:
                url = page.url or ""
            except Exception:
                url = ""
            if url.startswith("about:"):
                return
            try:
                await page.goto("about:blank", wait_until="commit", timeout=15_000)
            except Exception as exc:
                self.logger.warning(
                    "x_feed_park_failed",
                    extra={"event_type": "x_profile", "error": str(exc)},
                )
                return
            self.logger.info("x_feed_parked", extra={"event_type": "x_profile"})

    async def shutdown_attached_browser(self) -> None:
        """Disconnect from Windows Chrome. The profile process is quit separately."""
        async with self._lock:
            if self._browser is None:
                return
            await self._drop_connection(reason="host_chrome_shutdown")

    async def fetch_recent_tweets(self, account: str, limit: int = 20) -> list[TweetData]:
        # Individual Playwright calls can hang with no timeout when Chrome stops
        # responding, which would freeze the poll loop indefinitely.
        budget = self.poll_timeout_seconds
        if self.require_login and not self._login_checked:
            budget += self.login_timeout_seconds
        try:
            tweets = await asyncio.wait_for(
                self.fetch_tweets_since(
                    account=account,
                    since=datetime(1970, 1, 1, tzinfo=timezone.utc),
                    max_scrolls=0,
                    scroll_pause_ms=0,
                ),
                timeout=budget,
            )
        except asyncio.TimeoutError as exc:
            async with self._lock:
                await self._drop_connection(reason="poll_timeout")
            raise RuntimeError(
                f"playwright_poll_timeout: Chrome did not respond within {budget:g}s"
            ) from exc
        # fetch_tweets_since returns oldest-first. A pinned post on the first screen
        # must not push the newest tweets out of this slice.
        if limit <= 0:
            return []
        return tweets[-limit:]

    async def fetch_tweets_since(
        self,
        account: str,
        since: datetime,
        max_scrolls: int | None = None,
        scroll_pause_ms: int | None = None,
    ) -> list[TweetData]:
        if async_playwright is None:
            raise RuntimeError("playwright is unavailable in this environment")

        since_utc = _as_utc(since)
        scroll_limit = self.backfill_max_scrolls if max_scrolls is None else max_scrolls
        pause_ms = self.backfill_scroll_pause_ms if scroll_pause_ms is None else scroll_pause_ms

        async def collect(page: Page) -> dict[str, TweetData]:
            await self._ensure_authenticated(page)
            await self._goto_profile(page, account)
            return await self._scroll_collect_tweets(
                page=page,
                since_utc=since_utc,
                max_scrolls=scroll_limit,
                scroll_pause_ms=pause_ms,
            )

        async with self._lock:
            collected = await self._run_with_reconnect(collect)

        return sorted(
            [tweet for tweet in collected.values() if tweet.posted_at >= since_utc],
            key=lambda item: item.posted_at,
        )

    async def fetch_tweets_between(
        self,
        account: str,
        start_at: datetime,
        end_at: datetime,
        max_tweets: int = 10_000,
        max_scrolls: int = 2_000,
        scroll_pause_ms: int = 1_000,
    ) -> list[TweetData]:
        """Backfill tweets within a datetime range by scrolling the timeline."""
        if async_playwright is None:
            raise RuntimeError("playwright is unavailable in this environment")

        if max_tweets <= 0:
            return []

        start_at = _as_utc(start_at)
        end_at = _as_utc(end_at)
        if start_at > end_at:
            raise ValueError("start_at must be <= end_at")

        async def collect(page: Page) -> dict[str, TweetData]:
            await self._ensure_authenticated(page)
            await self._goto_profile(page, account)

            collected: dict[str, TweetData] = {}
            stagnant_cycles = 0

            for _ in range(max_scrolls):
                rows = await self._extract_profile_rows(page)
                before_count = len(collected)
                saw_older_than_start = False

                for tweet in _rows_to_tweets(rows):
                    posted_at_utc = _as_utc(tweet.posted_at)
                    tweet.posted_at = posted_at_utc
                    if posted_at_utc < start_at:
                        saw_older_than_start = True
                    if posted_at_utc < start_at or posted_at_utc > end_at:
                        continue
                    if tweet.tweet_id not in collected:
                        collected[tweet.tweet_id] = tweet

                added = len(collected) - before_count
                if added == 0:
                    stagnant_cycles += 1
                else:
                    stagnant_cycles = 0

                if len(collected) >= max_tweets:
                    break
                if saw_older_than_start and stagnant_cycles >= 2:
                    break
                if stagnant_cycles >= 8:
                    break

                previous_height = await page.evaluate("document.body.scrollHeight")
                await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                await page.wait_for_timeout(scroll_pause_ms)
                current_height = await page.evaluate("document.body.scrollHeight")
                if current_height <= previous_height and added == 0:
                    stagnant_cycles += 1

            return collected

        async with self._lock:
            collected = await self._run_with_reconnect(collect)
            self.logger.info(
                "playwright_backfill_window_complete",
                extra={
                    "event_type": "backfill",
                    "account": account,
                    "count": len(collected),
                    "start_at": start_at.isoformat(),
                    "end_at": end_at.isoformat(),
                },
            )
            return sorted(collected.values(), key=lambda tweet: tweet.posted_at)

    async def close(self) -> None:
        async with self._lock:
            if self._context is not None and not self._attached_via_cdp:
                await self._context.close()
                self._context = None
                self._page = None
            if self._browser is not None and not self._attached_via_cdp:
                try:
                    await self._browser.close()
                except Exception:
                    pass
            # A CDP Chrome is the Windows profile that holds the X login.
            # Disconnect only. The worker quits that process after the close.
            self._browser = None
            if self._playwright is not None:
                await self._playwright.stop()
                self._playwright = None

    async def _run_with_reconnect(
        self, operation: Callable[[Page], Awaitable[_T]]
    ) -> _T:
        """Run ``operation`` on the page, reconnecting once if the browser went away.

        Caller must hold ``self._lock``.
        """
        for attempt in (1, 2):
            try:
                page = await self._ensure_page()
                return await operation(page)
            except Exception as exc:
                if not _is_browser_gone_error(exc):
                    raise
                await self._drop_connection(reason=str(exc))
                if attempt == 2:
                    raise
        raise AssertionError("unreachable")

    async def _drop_connection(self, *, reason: str) -> None:
        """Forget the current browser so the next fetch reconnects. Caller must hold ``self._lock``."""
        page_was_open = self._page is not None
        context, browser, playwright = self._context, self._browser, self._playwright
        attached_via_cdp = self._attached_via_cdp
        self._page = None
        self._context = None
        self._browser = None
        self._playwright = None
        self._attached_via_cdp = False
        self._login_checked = False
        self._heavy_resources_blocked = False

        if page_was_open:
            self.logger.warning(
                "playwright_connection_reset",
                extra={"event_type": "playwright_context", "reason": reason},
            )
        # Never close an attached CDP browser: it is the user's logged-in Chrome.
        if context is not None and not attached_via_cdp:
            await _quietly(context.close())
        if browser is not None and not attached_via_cdp:
            await _quietly(browser.close())
        if playwright is not None:
            await _quietly(playwright.stop())

    async def _ensure_page(self) -> Page:
        if self._page is not None:
            browser_alive = self._browser is None or self._browser.is_connected()
            if browser_alive and not self._page.is_closed():
                await self._block_heavy_resources(self._page)
                return self._page
            await self._drop_connection(reason="page_or_browser_closed")

        self._page = await self._open_page()
        await self._block_heavy_resources(self._page)
        return self._page

    async def _block_heavy_resources(self, page: Page) -> None:
        """Skip images, video, and fonts. Tweet text does not need them."""
        if self._heavy_resources_blocked:
            return

        async def handler(route) -> None:
            try:
                if route.request.resource_type in {"image", "media", "font"}:
                    await route.abort()
                else:
                    await route.continue_()
            except Exception:
                return

        try:
            await page.route("**/*", handler)
        except Exception as exc:
            self.logger.warning(
                "x_resource_block_failed",
                extra={"event_type": "x_profile", "error": str(exc)},
            )
            return
        self._heavy_resources_blocked = True

    async def _open_page(self) -> Page:
        self._playwright = await async_playwright().start()
        if self.cdp_url:
            self._attached_via_cdp = True
            try:
                self._browser = await self._playwright.chromium.connect_over_cdp(
                    self.cdp_url, timeout=self.timeout_ms
                )
            except Exception as exc:
                await self._drop_connection(reason="cdp_connection_failed")
                raise RuntimeError(
                    "playwright_cdp_connection_failed: start Chrome with remote debugging "
                    f"or clear PLAYWRIGHT_CDP_URL in .env (tried {self.cdp_url})"
                ) from exc
            contexts = self._browser.contexts
            self._context = contexts[0] if contexts else await self._browser.new_context()
            self.logger.info(
                "playwright_attached_existing_chrome",
                extra={
                    "event_type": "playwright_context",
                    "cdp_url": self.cdp_url,
                },
            )
        else:
            profile_dir = str(Path(self.user_data_dir).expanduser().resolve())
            browser_channel = self.channel.strip() or None

            self._context = await self._playwright.chromium.launch_persistent_context(
                user_data_dir=profile_dir,
                channel=browser_channel,
                headless=self.headless,
                ignore_default_args=["--enable-automation"],
                args=["--disable-blink-features=AutomationControlled"],
                viewport={"width": 1440, "height": 900},
            )
            self.logger.info(
                "playwright_persistent_context_ready",
                extra={
                    "event_type": "playwright_context",
                    "profile_dir": profile_dir,
                    "headless": self.headless,
                    "channel": browser_channel or "default",
                },
            )

        pages = [page for page in self._context.pages if not page.is_closed()]
        return pages[0] if pages else await self._context.new_page()

    async def _ensure_authenticated(self, page: Page) -> None:
        if self._login_checked:
            return

        await page.goto("https://x.com/home", wait_until="domcontentloaded", timeout=self.timeout_ms)
        login_required = await _is_login_required(page)
        if not login_required:
            self._login_checked = True
            self.logger.info(
                "x_session_already_authenticated",
                extra={"event_type": "x_auth"},
            )
            return

        if not self.require_login:
            raise RuntimeError(
                "x_login_required: the saved X session is logged out. "
                "Log in once in the bot Chrome window. That profile is reused after the daily restart."
            )

        if self.headless:
            raise RuntimeError("x_login_required_but_browser_is_headless")

        if self._attached_via_cdp:
            self.logger.warning(
                "x_login_required_in_attached_chrome",
                extra={
                    "event_type": "x_auth",
                    "message_hint": "Please login to x.com in your existing Chrome window.",
                },
            )
            await page.goto("https://x.com/i/flow/login", wait_until="domcontentloaded", timeout=self.timeout_ms)
        else:
            self.logger.warning(
                "x_login_required_manual_action",
                extra={
                    "event_type": "x_auth",
                    "message_hint": "Complete login in opened Chrome window. Session will persist.",
                },
            )
            await page.goto("https://x.com/i/flow/login", wait_until="domcontentloaded", timeout=self.timeout_ms)

        deadline = time.monotonic() + max(30, self.login_timeout_seconds)
        while time.monotonic() < deadline:
            await asyncio.sleep(2)
            if not await _is_login_required(page):
                self._login_checked = True
                self.logger.info(
                    "x_login_completed_and_persisted",
                    extra={"event_type": "x_auth"},
                )
                return
        raise RuntimeError("x_login_timeout_waiting_for_manual_auth")

    async def _goto_profile(self, page: Page, account: str) -> None:
        url = f"https://x.com/{account}"
        last_error: Exception | None = None

        for attempt in range(1, self.profile_load_retries + 1):
            try:
                if attempt > 1:
                    self.logger.warning(
                        "x_profile_load_retry",
                        extra={
                            "event_type": "x_profile",
                            "account": account,
                            "attempt": attempt,
                            "max_attempts": self.profile_load_retries,
                            "last_error": str(last_error) if last_error else None,
                        },
                    )
                    await asyncio.sleep(min(2.0 * (attempt - 1), 6.0))
                    # Re-warm session before another profile hit (helps after 403/429-style blocks).
                    self._login_checked = False
                    try:
                        await self._ensure_authenticated(page)
                    except Exception as auth_exc:
                        self.logger.warning(
                            "x_profile_reauth_failed",
                            extra={
                                "event_type": "x_profile",
                                "account": account,
                                "error": str(auth_exc),
                            },
                        )

                await page.goto(url, wait_until="domcontentloaded", timeout=self.timeout_ms)
                await page.wait_for_timeout(1_500)

                if await _x_timeline_error_visible(page):
                    self.logger.warning(
                        "x_timeline_error_detected",
                        extra={
                            "event_type": "x_profile",
                            "account": account,
                            "attempt": attempt,
                            "url": page.url,
                        },
                    )
                    if await _click_x_timeline_retry(page):
                        await page.wait_for_timeout(2_500)
                    elif attempt < self.profile_load_retries:
                        last_error = RuntimeError("x_timeline_error_visible")
                        continue

                await self._ensure_posts_tab(page)
                await page.wait_for_selector("article", timeout=self.timeout_ms)
                return
            except Exception as exc:
                last_error = exc
                retryable = _is_retryable_navigation_error(exc) or (
                    PlaywrightTimeoutError is not None and isinstance(exc, PlaywrightTimeoutError)
                )
                if PlaywrightTimeoutError is not None and isinstance(exc, PlaywrightTimeoutError):
                    self.logger.warning(
                        "x_profile_articles_timeout",
                        extra={
                            "event_type": "x_profile",
                            "account": account,
                            "attempt": attempt,
                            "url": page.url,
                            "timeline_error": await _x_timeline_error_visible(page),
                            "article_count": await page.locator("article").count(),
                        },
                    )
                elif _is_retryable_navigation_error(exc):
                    self.logger.warning(
                        "x_profile_navigation_failed",
                        extra={
                            "event_type": "x_profile",
                            "account": account,
                            "attempt": attempt,
                            "error": str(exc),
                            "headless": self.headless,
                            "channel": self.channel,
                        },
                    )
                if retryable and attempt < self.profile_load_retries:
                    continue
                if PlaywrightTimeoutError is not None and isinstance(exc, PlaywrightTimeoutError):
                    raise RuntimeError("playwright_timeout_loading_x_profile") from exc
                if _is_retryable_navigation_error(exc):
                    raise RuntimeError(
                        "playwright_http_blocked_loading_x_profile: "
                        "X rejected the profile request (often headless/chromium). "
                        "Set PLAYWRIGHT_HEADLESS=false and PLAYWRIGHT_CHANNEL=chrome, "
                        "re-login in the opened window if prompted, then restart."
                    ) from exc
                raise

        if last_error is not None:
            if PlaywrightTimeoutError is not None and isinstance(last_error, PlaywrightTimeoutError):
                raise RuntimeError("playwright_timeout_loading_x_profile") from last_error
            raise last_error

    async def _ensure_posts_tab(self, page: Page) -> None:
        if await page.locator("article").count() > 0:
            return
        posts_tab = page.get_by_role("tab", name="Posts", exact=True)
        if await posts_tab.count() > 0:
            await posts_tab.first.click(timeout=5_000)
            await page.wait_for_timeout(750)

    async def _extract_raw_profile_rows(self, page: Page) -> list[dict]:
        try:
            rows = await page.eval_on_selector_all("article", _EXTRACT_ARTICLE_ROWS_JS)
            if isinstance(rows, list):
                return [row for row in rows if isinstance(row, dict)]
            return []
        except Exception as exc:
            if PlaywrightTimeoutError is not None and isinstance(exc, PlaywrightTimeoutError):
                raise RuntimeError("playwright_timeout_loading_x_profile") from exc
            raise

    async def _expand_show_more(self, page: Page) -> None:
        selectors = (
            '[data-testid="tweet-text-show-more-link"]',
            'article span:text-is("Show more")',
            'article button:text-is("Show more")',
        )
        for selector in selectors:
            locator = page.locator(selector)
            try:
                count = await locator.count()
            except Exception:
                continue
            for index in range(min(count, 20)):
                try:
                    await locator.nth(index).click(timeout=1_500)
                except Exception:
                    continue
        try:
            await page.wait_for_timeout(350)
        except Exception:
            return

    async def _read_status_post(self, page: Page, tweet_id: str, url: str) -> dict | None:
        detail = None
        try:
            detail = await page.context.new_page()
            status_timeout = min(self.timeout_ms, 20_000)
            await detail.goto(url, wait_until="domcontentloaded", timeout=status_timeout)
            await detail.wait_for_selector("article", timeout=status_timeout)
            await self._expand_show_more(detail)
            rows = await self._extract_raw_profile_rows(detail)
            for row in rows:
                if _extract_status_id(str(row.get("href") or "")) == tweet_id:
                    return row
            return None
        except Exception as exc:
            self.logger.warning(
                "tweet_status_expand_failed",
                extra={"event_type": "tweet_text", "tweet_id": tweet_id, "error": str(exc)},
            )
            return None
        finally:
            if detail is not None:
                try:
                    await detail.close()
                except Exception:
                    pass

    async def _complete_profile_rows(self, page: Page, rows: list[dict]) -> list[dict]:
        from app.parsing.tweet_text import tweet_needs_full_text, tweet_text_is_truncated

        # Do not click Show more on the timeline. That control can navigate the
        # profile tab away from the feed. Expand on a separate status page.
        completed: list[dict] = []
        status_budget = 8
        for row in rows:
            text = str(row.get("text") or "")
            href = str(row.get("href") or "")
            tweet_id = _extract_status_id(href)
            cached = self._full_text_cache.get(tweet_id or "")
            if cached and len(cached) >= len(text) and not tweet_text_is_truncated(cached):
                row = {**row, "text": cached, "text_truncated": False}
                completed.append(row)
                continue
            needs_full = bool(tweet_id) and (tweet_text_is_truncated(text) or tweet_needs_full_text(text))
            expanded = False
            if needs_full and status_budget > 0:
                status_budget -= 1
                url = href if href.startswith("http") else f"https://x.com{href}"
                fuller = await self._read_status_post(page, tweet_id or "", url)
                if fuller is not None and str(fuller.get("text") or "").strip():
                    full_text = str(fuller.get("text") or "")
                    if len(full_text) >= len(text) and not tweet_text_is_truncated(full_text):
                        row = {**row, "text": full_text}
                        if fuller.get("media"):
                            row["media"] = fuller.get("media")
                        text = full_text
                        expanded = True
                        self._full_text_cache[tweet_id or ""] = full_text
            truncated = tweet_text_is_truncated(text) or (needs_full and not expanded)
            row = {**row, "text_truncated": truncated}
            completed.append(row)
        return completed

    async def _extract_profile_rows(self, page: Page) -> list[dict]:
        rows = await self._extract_raw_profile_rows(page)
        return await self._complete_profile_rows(page, rows)

    async def _scroll_collect_tweets(
        self,
        page: Page,
        since_utc: datetime,
        max_scrolls: int,
        scroll_pause_ms: int,
    ) -> dict[str, TweetData]:
        collected: dict[str, TweetData] = {}
        pinned_ids: set[str] = set()
        timed_ids: set[str] = set()
        stagnant_rounds = 0

        for scroll_idx in range(max_scrolls + 1):
            rows = await self._extract_profile_rows(page)
            new_in_round = 0
            for row in rows:
                tweet = _row_to_tweet(row)
                if tweet is None:
                    continue
                if _row_is_pinned(row):
                    pinned_ids.add(tweet.tweet_id)
                parseable_time = _has_parseable_x_datetime(row.get("datetime"))
                if parseable_time:
                    timed_ids.add(tweet.tweet_id)
                existing = collected.get(tweet.tweet_id)
                if existing is not None:
                    if parseable_time:
                        existing.posted_at = tweet.posted_at
                    continue
                collected[tweet.tweet_id] = tweet
                new_in_round += 1

            # A pinned post sits at the top of the profile and is often older
            # than `since`. Using the global minimum would stop on scroll 0.
            # Also wait until a chronological tweet inside the window has been
            # seen, so a pin-only first paint cannot abort the backfill.
            boundary_tweets = [
                tweet for tweet in collected.values() if tweet.tweet_id in timed_ids
            ]
            chronological = chronological_timeline_tweets(boundary_tweets, pinned_ids)
            oldest = min((tweet.posted_at for tweet in chronological), default=None)
            saw_in_window = any(tweet.posted_at >= since_utc for tweet in chronological)
            if oldest is not None and oldest < since_utc and saw_in_window:
                self.logger.info(
                    "backfill_reached_since_boundary",
                    extra={
                        "event_type": "backfill",
                        "oldest_posted_at": oldest.isoformat(),
                        "since": since_utc.isoformat(),
                        "scroll_round": scroll_idx,
                        "collected": len(collected),
                    },
                )
                break

            if scroll_idx >= max_scrolls:
                break

            if new_in_round == 0:
                stagnant_rounds += 1
                if stagnant_rounds >= 3:
                    self.logger.info(
                        "backfill_stopped_no_new_tweets",
                        extra={
                            "event_type": "backfill",
                            "scroll_round": scroll_idx,
                            "collected": len(collected),
                        },
                    )
                    break
            else:
                stagnant_rounds = 0

            await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
            await page.wait_for_timeout(max(scroll_pause_ms, 0))

        return collected


class MockTwitterClient:
    """In-memory fake Twitter client for deterministic tests."""

    def __init__(self) -> None:
        self._tweets: list[TweetData] = []

    def add_tweet(self, tweet: TweetData) -> None:
        self._tweets.insert(0, tweet)

    async def fetch_recent_tweets(self, account: str, limit: int = 20) -> list[TweetData]:
        return self._tweets[:limit]

    async def fetch_tweets_since(
        self,
        account: str,
        since: datetime,
        max_scrolls: int = 150,
        scroll_pause_ms: int = 1500,
    ) -> list[TweetData]:
        since_utc = _as_utc(since)
        return sorted(
            [tweet for tweet in self._tweets if _as_utc(tweet.posted_at) >= since_utc],
            key=lambda item: item.posted_at,
        )


def _parse_x_datetime_strict(raw_datetime: object) -> datetime | None:
    if isinstance(raw_datetime, str) and raw_datetime:
        normalized = raw_datetime.replace("Z", "+00:00")
        try:
            return datetime.fromisoformat(normalized)
        except ValueError:
            return None
    return None


def _has_parseable_x_datetime(raw_datetime: object) -> bool:
    return _parse_x_datetime_strict(raw_datetime) is not None


def _parse_x_datetime(raw_datetime: object) -> datetime:
    parsed = _parse_x_datetime_strict(raw_datetime)
    if parsed is not None:
        return parsed
    return datetime.now(timezone.utc)


def _extract_status_id(href: str) -> str | None:
    match = PlaywrightTwitterClient.status_href_pattern.search(href)
    if match:
        return match.group(1)
    return None


def _row_is_pinned(row: dict) -> bool:
    return bool(row.get("isPinned"))


def chronological_timeline_tweets(
    tweets_in_timeline_order: list[TweetData],
    pinned_ids: set[str] | None = None,
) -> list[TweetData]:
    """Timeline tweets that can drive the ``since`` stop, in collection order.

    X profiles show a pinned post above newer tweets. That post, and any other
    out-of-order older post, must not drive the ``since`` stop condition.
    """
    pinned = pinned_ids or set()
    ordered = [tweet for tweet in tweets_in_timeline_order if tweet.tweet_id not in pinned]
    if not ordered:
        return []

    newest_after: list[datetime | None] = [None] * len(ordered)
    running_newest: datetime | None = None
    for index in range(len(ordered) - 1, -1, -1):
        newest_after[index] = running_newest
        posted_at = ordered[index].posted_at
        if running_newest is None or posted_at > running_newest:
            running_newest = posted_at

    return [
        tweet
        for index, tweet in enumerate(ordered)
        if newest_after[index] is None or tweet.posted_at >= newest_after[index]
    ]


def oldest_chronological_posted_at(
    tweets_in_timeline_order: list[TweetData],
    pinned_ids: set[str] | None = None,
) -> datetime | None:
    """Oldest posted_at among chronological, non-pinned timeline tweets."""
    chronological = chronological_timeline_tweets(tweets_in_timeline_order, pinned_ids)
    if not chronological:
        return None
    return min(tweet.posted_at for tweet in chronological)


def _row_to_tweet(row: dict) -> TweetData | None:
    href = row.get("href")
    tweet_id = _extract_status_id(href or "")
    if not tweet_id:
        return None

    from app.parsing.x_chrome import strip_x_page_chrome

    raw_text = (row.get("text") or "").strip()
    # Retweets keep their original text so another account's post is not
    # rewritten into something that looks like our own alert.
    text = raw_text if row.get("isRetweet") else strip_x_page_chrome(raw_text)
    absolute_url = href if isinstance(href, str) and href.startswith("http") else f"https://x.com{href}"
    from app.parsing.tweet_text import tweet_text_is_truncated

    media = row.get("media") if isinstance(row.get("media"), list) else []
    truncated = bool(row.get("text_truncated")) or tweet_text_is_truncated(text) or tweet_text_is_truncated(raw_text)
    return TweetData(
        tweet_id=tweet_id,
        text=text,
        posted_at=_as_utc(_parse_x_datetime(row.get("datetime"))),
        is_reply=bool(row.get("isReply")),
        is_retweet=bool(row.get("isRetweet")),
        url=absolute_url,
        text_truncated=truncated,
        media_urls=[str(item) for item in media if item],
    )


def body_indicates_x_timeline_error(body_text: str) -> bool:
    lowered = body_text.lower()
    return "something went wrong" in lowered or "try reloading" in lowered


def _is_retryable_navigation_error(exc: BaseException) -> bool:
    """True for transient Chromium/X navigation failures worth retrying."""
    message = str(exc).lower()
    markers = (
        "err_http_response_code_failure",
        "err_connection_reset",
        "err_connection_closed",
        "err_connection_refused",
        "err_network_changed",
        "err_timed_out",
        "err_aborted",
        "err_empty_response",
        "err_internet_disconnected",
        "net::err_",
        "navigation failed",
        "ns_error_net",
    )
    return any(marker in message for marker in markers)


def _is_browser_gone_error(exc: BaseException) -> bool:
    """True when the page, context, or browser connection no longer exists."""
    message = str(exc).lower()
    markers = (
        "target page, context or browser has been closed",
        "browser has been closed",
        "target closed",
        "browser closed",
        "connection closed",
        "browser has disconnected",
    )
    return any(marker in message for marker in markers)


async def _quietly(awaitable: Awaitable[object], timeout_seconds: float = 10) -> None:
    try:
        await asyncio.wait_for(awaitable, timeout=timeout_seconds)
    except Exception:
        pass


async def _x_timeline_error_visible(page: Page) -> bool:
    try:
        body_text = await page.evaluate("() => document.body?.innerText || ''")
    except Exception:
        return False
    if not isinstance(body_text, str):
        return False
    return body_indicates_x_timeline_error(body_text)


async def _click_x_timeline_retry(page: Page) -> bool:
    for pattern in (r"^Retry$", r"^Reload$", r"Try again"):
        button = page.get_by_role("button", name=re.compile(pattern, re.IGNORECASE))
        if await button.count() > 0:
            await button.first.click(timeout=5_000)
            return True
    return False


async def _is_login_required(page: Page) -> bool:
    url = page.url.lower()
    if "/i/flow/login" in url:
        return True

    if await page.locator('input[name="text"]').count() > 0:
        return True
    if await page.locator('input[name="password"]').count() > 0:
        return True
    if await page.locator('a[href="/i/flow/login"]').count() > 0:
        return True

    return False


def _rows_to_tweets(rows: list[dict]) -> list[TweetData]:
    tweets: list[TweetData] = []
    seen_ids: set[str] = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        href = row.get("href")
        tweet_id = _extract_status_id(href or "")
        if not tweet_id or tweet_id in seen_ids:
            continue
        seen_ids.add(tweet_id)

        posted_at = _parse_x_datetime(row.get("datetime"))
        text = (row.get("text") or "").strip()
        absolute_url = href if isinstance(href, str) and href.startswith("http") else f"https://x.com{href}"
        from app.parsing.tweet_text import tweet_text_is_truncated

        media = row.get("media") if isinstance(row.get("media"), list) else []
        tweets.append(
            TweetData(
                tweet_id=tweet_id,
                text=text,
                posted_at=_as_utc(posted_at),
                is_reply=bool(row.get("isReply")),
                is_retweet=bool(row.get("isRetweet")),
                url=absolute_url,
                text_truncated=bool(row.get("text_truncated")) or tweet_text_is_truncated(text),
                media_urls=[str(item) for item in media if item],
            )
        )
    return tweets


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)
