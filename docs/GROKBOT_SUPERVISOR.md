# Grokbot supervisor

Optional hooks so an external supervisor (Saahil's Grok Bot) can watch the home runner and place a decision on tweets the parser will not confidently trade.

Everything here is **off by default**. Phone alerts (`ALERT_WEBHOOK_URL` / ntfy) and the healthchecks ping are unchanged.

## Kill switch

Set any of these and restart the bot (`sudo systemctl restart twitter-bot`):

| What you want to stop | Set |
| --- | --- |
| Outbound events | `GROKBOT_WEBHOOK_URL` empty (or unset) |
| Inbound decisions | `EXTERNAL_DECISIONS_ENABLED=false` **or** `EXTERNAL_DECISION_SECRET` empty |
| The public URL | `sudo tailscale funnel off` (and stop `external_decision_proxy.py`) |

The decision route returns **404** unless both `EXTERNAL_DECISIONS_ENABLED=true` and a non-empty `EXTERNAL_DECISION_SECRET` are set. A missing webhook URL makes outbound sends a no-op. Neither path can crash or block the trading loop: webhook failures are logged after a short timeout and two retries.

## Environment variables (runner)

```bash
GROKBOT_WEBHOOK_URL=https://example.invalid/hooks/trading-bot
GROKBOT_WEBHOOK_SECRET=long-random-string
EXTERNAL_DECISIONS_ENABLED=true
EXTERNAL_DECISION_SECRET=different-long-random-string
# EXTERNAL_DECISION_MAX_AGE_MINUTES=15
# EXTERNAL_DECISION_MAX_TRADES=3
# EXTERNAL_DECISION_RATE_LIMIT_PER_MINUTE=30
```

Restart after editing `.env`.

## 1. Outbound events

When `GROKBOT_WEBHOOK_URL` is set, the bot `POST`s JSON:

- `Content-Type: application/json`
- `Authorization: Bearer <GROKBOT_WEBHOOK_SECRET>`
- Body always includes `event_type`, `ts` (UTC `YYYY-MM-DDTHH:MM:SSZ`), and `host` (machine hostname), plus the fields below.

Sends run on a background thread (3s timeout, then 0.25s and 0.5s backoff, two retries). Redirects are not followed. Identical outage states are not repeated until the state clears (same idea as the ntfy alerts). One tweet produces at most one `uncertain_tweet`.

### Event types

| `event_type` | When | Extra fields |
| --- | --- | --- |
| `bot_started` | Process start (boot, crash restart, manual restart) | `text` |
| `worker_error` | One orchestrator iteration raised. Cleared after a later successful iteration | `error` |
| `x_feed_down` | Tweet fetch has failed `X_FEED_DOWN_ALERT_AFTER_FAILURES` polls in a row (default 5). Once, until recovery | `error`, `consecutive_failures`, `text` |
| `x_feed_recovered` | The next successful fetch after `x_feed_down` | `text` |
| `x_login_required` | The feed failure looks like a logged-out X session (`x_login_required` / logged out). Sent in addition to `x_feed_down`, once until recovery | `error`, `text` |
| `robinhood_logged_out` | Robinhood session is logged out or rate-limited. Once per status until login | `status` (`logged_out` or `rate_limited`), `error`, `text` |
| `robinhood_auth_failed` | Password / device-approval login failed. Once per error string until a later successful login | `error` |
| `robinhood_auth_expiring` | Pickle-age warning the bot already raises (`warn` or `critical`). Once per status until it returns to `ok` | `status`, `days_remaining`, `age_days`, `text` |
| `watchdog_restarted` | `scripts/runner/watchdog.sh` restarted the service, or systemd's own restart count increased | `reason` |
| `watchdog_gave_up` | Watchdog hit its max X-feed restarts and stopped restarting | `reason` |
| `uncertain_tweet` | A newly ingested target-account tweet was held or dropped for low confidence / ambiguity. See the rule below | `tweet_id`, `tweet_url`, `tweet_text`, `posted_at`, `ingested_at`, `bot_parse` |
| `whole_share_qty_zero` | A fractional order was rejected (or the name is not fractionally tradable) and `floor(dollars / price)` or `floor(shares)` is 0, so nothing was sent | `ticker`, `action`, `amount_usd`, `tweet_id`, `reason`, `text` |

`bot_parse`:

```json
{
  "action": "BUY",
  "tickers": ["XYZ"],
  "confidence": 0.55,
  "allocation_pct": 2.0,
  "rejection_reason": "below_non_header_confidence",
  "legs": [
    {
      "action": "BUY",
      "ticker": "XYZ",
      "confidence": 0.55,
      "rejection_reason": "below_non_header_confidence",
      "allocation_pct": 2.0
    }
  ]
}
```

`allocation_pct` / `sell_fraction` are omitted on the top-level object unless exactly one leg has that field. `action` is `MIXED` when uncertain legs disagree. `legs` is extra detail; the required summary fields are always present.

### Name differences vs ntfy

ntfy text is unchanged:

- Pickle-age ntfy event stays `robinhood_auth_age`. The supervisor event is `robinhood_auth_expiring`.
- Watchdog ntfy titles stay `bot_restarted` and `x_feed_down`. The supervisor gets `watchdog_restarted` and `watchdog_gave_up` so a watchdog action is not confused with the bot's own feed alert.

Trade fills, digest checkpoints, and ordinary risk rejections are **not** forwarded.

### What counts as uncertain

Evaluated on each **newly ingested** tweet in the live poll (not historical backfill):

1. **Held, not traded.** A Trade-header BUY/SELL whose confidence is under `SIGNAL_TRADE_HEADER_REVIEW_CONFIDENCE` (default 0.5) is `needs_review` / `trade_header_low_conf`. The bot records the leg (`rejection_reason=held_for_supervisor`) and does **not** place an order. The same `uncertain_tweet` event carries the full `bot_parse` so the supervisor can confirm with `POST /external/decision` or hand it to Saahil. High-confidence Trade-header legs (at or above that threshold, `needs_review` false) still auto-trade. There is no flag to turn the low-confidence auto-trade back on. A stop setup with no price (`stop_missing_price`) is also flagged uncertain; it is not a Trade-header confidence hold.
2. **Bare ticker under a Trade header.** `🚨Trade🚨 Buying RGTZ` has no `$`. The bot picks up a plausible all-caps equity token of 2–5 letters and holds it with `review_reason=trade_header_bare_ticker`. Macro and finance acronyms such as `CPI`, `EMA`, `RR`, `CFO`, `DCA`, `IPO`, `AX`, `NSA`, `DOWN`, and `CNN` are excluded. Tweets without a Trade header still ignore unknown bare tickers. `🚨Swing trade🚨` and `🚨Swing Trade Exit🚨` are trade headers. `🚨Options Trade🚨` is not. A swing exit sells only the shares this bot bought on that swing; if those shares are not in the database the leg is held as `swing_exit_unmatched` and an `uncertain_tweet` is sent. Leading X page chrome (`Name`, `@handle`, `31s`, `Subscribers`) is removed before the header is read. Reposts are left unchanged.
3. **Dropped for low confidence.** A BUY/SELL candidate **without** a Trade header whose confidence is under `SIGNAL_NON_HEADER_MIN_CONFIDENCE` (default 0.90), and which the parser did **not** turn into a watch. The stored action stays `IGNORE` (the bot does not trade it). `bot_parse.action` is the candidate action the gate suppressed, and `rejection_reason` is `below_non_header_confidence`.

Not uncertain:

- Confident `IGNORE` (commentary, options language, past-sale recap, anything that never became a trade candidate).
- `WATCH` (the parser committed to the watchlist).
- A confident BUY/SELL that risk later blocks (cooldown, market hours, cash, daily limit, no position).

The tweet row is marked `uncertain` so `POST /external/decision` can accept it. That flag is what "must have been flagged as uncertain" means.

## 2. Inbound `POST /external/decision`

Enabled only when `EXTERNAL_DECISIONS_ENABLED=true` and `EXTERNAL_DECISION_SECRET` is set. Otherwise **404**.

### Auth

Headers:

- `X-Timestamp`: unix seconds
- `X-Signature`: `sha256=<hex HMAC-SHA256 of "<timestamp>.<raw body>">` using `EXTERNAL_DECISION_SECRET`

The timestamp in the signed string is the header value (no extra whitespace). Rejected with **401** when the header is missing (`missing_auth`), the timestamp is not an integer (`bad_timestamp`), it is more than 5 minutes from the server clock (`stale_timestamp`), or the HMAC does not match (`bad_signature`). Comparison is constant-time. Body larger than 64 KiB is **413**. More than `EXTERNAL_DECISION_RATE_LIMIT_PER_MINUTE` requests per minute from one client address (default 30) is **429**.

### Body

```json
{
  "tweet_id": "1234567890",
  "trades": [
    {"ticker": "NVDA", "action": "BUY", "allocation_pct": 2}
  ],
  "confidence": 0.8,
  "rationale": "Parser was under the non-header bar; this is an add."
}
```

`action` is `BUY` or `SELL`. A trade has at most one of `allocation_pct` (BUY, 0–100) or `sell_fraction` (SELL, greater than 0). `confidence` is 0–1. `rationale` is a non-empty string up to 4000 characters.

### Server rules (enforced regardless of the body)

Checked in this order. Signature failures, unknown tweets, non-uncertain tweets, stale tweets, pause, and "outside the trading window" are **not** stored, so a later signed retry can still place.

| Result | HTTP | Stored (locks the tweet) |
| --- | --- | --- |
| Bad signature / stale timestamp | 401 | no |
| Rate limit | 429 | no |
| Tweet id not in the DB | 404 `tweet_not_found` | no |
| Tweet was not flagged uncertain | 422 `not_uncertain` | no |
| `posted_at` older than `EXTERNAL_DECISION_MAX_AGE_MINUTES` (default 15) | 422 `tweet_too_old` | no |
| Bot or its account manager is paused | 200 `bot_paused` | no |
| Outside Mon–Fri 7:00–20:00 ET while `TRADING_WINDOW_ENABLED` is true | 200 `outside_trading_window` | no |
| Option fields (`strike`, `expiry` / `expiration`, `call` / `put`, `contracts`, `option_type`, …) or an option-like ticker (OCC symbol, any digit, the words call/put) | 200 `options_not_supported` | yes |
| More than `EXTERNAL_DECISION_MAX_TRADES` legs (default 3), duplicate tickers, a non-equity symbol, both size fields, a size field on the wrong side, or any other extra trade field | 200 `needs_human` | yes |
| Otherwise each leg is run through the existing account manager | 200 per-trade result | yes |

A stored result is idempotent: a second signed call for that `tweet_id` returns the original JSON and places nothing, even if the new body differs. Retries still need a fresh timestamp and signature. `needs_human` and `options_not_supported` lock the tweet on purpose so the supervisor escalates to Saahil instead of reformulating the same idea into an order.

`outside_trading_window` is not queued for the next open. The 15-minute age limit would have expired by then. Retry inside the window while the tweet is still young enough.

### Per-trade execution

Each accepted leg is a normal signal with `source="grokbot"` and the rationale on the parsed signal and the trade. The dashboard trade list, tweet legs, balance-chart label, daily digest, and P&L (`grokbot_trade_count`) show that marker.

These existing checks still apply (they are not skipped):

- US equity/ETF symbols only (`^[A-Z]{1,5}$`). Option-like symbols never reach the broker.
- Cash only. Live buys use Robinhood **cash** (`cash`, then `portfolio_cash`, then `cash_available_for_withdrawal`). `buying_power` is never read for sizing. The notional is `min(requested allocation, available cash)`. Capping down to cash is allowed; exceeding cash is not (`exceeds_cash`, which the sizer should make unreachable). If live cash cannot be read, the buy is `insufficient_cash_data` and nothing is sent. An explicit `allocation_pct` does not add the cash-buffer haircut, but it still cannot exceed cash. Simulation has no broker cash figure, so paper buys use the CK sleeve percent and still never consult buying power.
- Sells require an open long. No position, or `sell_fraction` > 1, is `short_not_allowed` and is not shrunk into a full exit. A fraction ≤ 1 is capped by the existing max-sell notional (default 25% of the sleeve) and by shares held. The live parser path already clamps any sell to shares owned (`resolve_sell_order`); it does not open shorts.
- Market hours / trading window, cooldown, one trade per ticker per day, duplicate tweet, simulation vs live (`SIMULATION_MODE` / `ENABLE_LIVE_TRADING`). Decisions are not deferred overnight.
- Options language in tweets is already `IGNORE` on the parser path (calls, puts, strike, expiry). A ticker that still looks like an option is rejected by the risk manager (`options_not_supported`) and again inside the Robinhood broker before any order call.

### Response

```json
{
  "tweet_id": "1234567890",
  "accepted": true,
  "reason": null,
  "trades": [
    {
      "ticker": "NVDA",
      "action": "BUY",
      "accepted": true,
      "reason": "accepted",
      "order_id": "sim-abc123"
    }
  ]
}
```

`accepted` on the top level is true only when every leg was accepted. A mix is `accepted: false` with `reason: "partial"`. Each leg has `accepted`, `reason`, and `order_id` (null when nothing was placed).

### Signing examples

Python (this is the byte-exact reference):

```python
import hashlib, hmac, json, time, urllib.request

secret = "your-external-decision-secret"
url = "https://<node>.ts.net/external/decision"
body = json.dumps(
    {
        "tweet_id": "1234567890",
        "trades": [{"ticker": "NVDA", "action": "BUY", "allocation_pct": 2}],
        "confidence": 0.8,
        "rationale": "Parser was under the non-header bar; this is an add.",
    },
    separators=(",", ":"),
).encode()
timestamp = str(int(time.time()))
digest = hmac.new(secret.encode(), timestamp.encode() + b"." + body, hashlib.sha256).hexdigest()
request = urllib.request.Request(
    url,
    data=body,
    method="POST",
    headers={
        "Content-Type": "application/json",
        "X-Timestamp": timestamp,
        "X-Signature": f"sha256={digest}",
    },
)
print(urllib.request.urlopen(request, timeout=20).read().decode())
```

curl + openssl. The body file must be the exact signed bytes (no trailing newline added by the shell):

```bash
SECRET='your-external-decision-secret'
URL='https://<node>.ts.net/external/decision'
BODY='{"tweet_id":"1234567890","trades":[{"ticker":"NVDA","action":"BUY","allocation_pct":2}],"confidence":0.8,"rationale":"Parser was under the non-header bar; this is an add."}'
TS=$(date +%s)
SIG=$(printf '%s' "${TS}.${BODY}" | openssl dgst -sha256 -hmac "$SECRET" | awk '{print $NF}')
curl -sS -X POST "$URL" \
  -H "Content-Type: application/json" \
  -H "X-Timestamp: $TS" \
  -H "X-Signature: sha256=${SIG}" \
  --data-binary "$BODY"
```

## 3. Tailscale Funnel (WSL runner)

The dashboard, `/health`, and every other route stay on the tailnet (`http://<ubuntu-tailscale-ip>:8000`). Do **not** run `tailscale funnel` against port 8000.

Funnel only the one-path proxy, which answers 404 for everything except `POST /external/decision`:

```bash
cd ~/twitterInvestor
# Leave this running (systemd or a terminal). It binds 127.0.0.1:8001 only.
uv run python scripts/runner/external_decision_proxy.py
```

In another shell, on the same Ubuntu where Tailscale is logged in:

```bash
sudo tailscale funnel --bg http://127.0.0.1:8001
tailscale funnel status
```

Check from a network that is **not** on your tailnet:

- `GET https://<node>.ts.net/health` → `404` from the proxy (the bot's `/health` is not on the internet).
- `POST https://<node>.ts.net/external/decision` with no signature → `401` from the bot (the proxy forwarded it).
- `GET https://<node>.ts.net/external/decision` → `404`.

The proxy reads and discards `Content-Length` (up to 64 KiB) before every early reply, including 404. A rejected POST cannot leave its body on the keep-alive connection for the next request. A larger body gets `413` and `Connection: close`.

`tailscale funnel --set-path=/external/decision` is an alternative only if `tailscale funnel --help` lists `--set-path` **and** you have confirmed `/health` on the public URL does not reach the bot. The proxy does not depend on that flag.

Turn the public URL off:

```bash
sudo tailscale funnel off
# stop the proxy process
```

Then set `EXTERNAL_DECISIONS_ENABLED=false` and restart `twitter-bot` so the route itself is gone even on the tailnet.
