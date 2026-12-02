# Plan: multi-leg trade alerts, then stop-loss / options

Status: **Phase 1 implemented on `cursor/complex-orders-paper-2dee` (PR #10) — restart bot off-hours to load.**

Priority order:

1. **Multi-leg trade alerts** + **admin action hub** + stronger **trade alerts** (this phase).
2. **Stop-loss** (paper first, live later).
3. **Next types TBD** from low-confidence / misclassified historical tweets.

Out of scope until after (1) and (2): live options, trailing stops, shorts, spreads/rolls.

---

## Decisions locked

| Topic | Decision |
|---|---|
| Correction + execute | Label **and** place the corrected leg (not label-only) |
| After hours / 23/5 | Place as **GTC** so the order survives until it can fill (markets moving toward 23/5) |
| Missing legs | Dashboard **Add missing leg** so you can see / fix / manually trade |
| Execution order | **Sells before buys** in the same tweet (create liquidity for adds) |
| Live vs paper | Keep multi-leg **live** under existing trading switches |
| Retrain | Include classifier retrain **in this phase** |
| Alphabet symbol | **GOOGL** |
| Admin hub retention | Stay until you **dismiss** or **fix** |
| Dashboard URL in alerts | `http://100.125.147.2:8000/dashboard` |
| ntfy volume | **Always** on live successes; **especially** on failures (higher priority) |
| PR shape | **One PR**, separate commits, stay on `cursor/complex-orders-paper-2dee` |
| Golden case | QCOM full sell (~5%) + GOOGL 4% buy + 1% cash (tweet text below) |
| GTC scope | **All** live equity orders (`gtc` replaces `gfd`) — same daytime fill behavior; survives close / 23/5 |
| Extended hours | **`extendedHours=true`** on live equity orders (settings-gated so we can flip off) |
| Admin hub v1 | Failed trades, partial/missing multi-legs, needs-review trade alerts, RH reauth — dismiss/fix to clear |

Note: Phase 1 flips live equity orders to `timeInForce="gtc"` and `extendedHours=true` (settings-gated).

### Labeling storage (best judgment)

**Canonical store: `tweet_labels` (per `tweet_id` + `ticker` + action + segment text).**

Why: it already supports per-ticker ground truth and feeds retrain; `parser_feedback` is tweet-scoped (`unique tweet_id`) and cannot represent mixed multi-leg corrections.

Phase 1 work:

- Dashboard Wrong / Correct buttons become **per leg** and write `tweet_labels` (same shape as review-queue).
- Migrate or dual-write: keep reading old `parser_feedback` for history, but new multi-leg corrections go to `tweet_labels` only.
- Export / retrain uses **one example per leg**.
- Optional later cleanup: stop writing tweet-scoped `parser_feedback` once the UI is fully per-leg.

### Golden tweet (2026-11-24)

```
🚨Trade🚨 Hey guys, Sold the 5% position in $QCOM at $165.30 for an about a 4% loss.
Opened a 4% position in $GOOGL at $277.78 and moved the other 1% to cash.
This gives me a tiny bit of cash and lowers my growth exposure.
Always happy to add Mags, especially in these markets.
```

Expected legs: `SELL $QCOM` (full / ~100% of position), `BUY $GOOGL` (~4% port). Cash remainder is not a trade leg.

---

## Current state (what already exists)

### Parsing / execution

- `segment_trade_units` → one segment per cashtag; hybrid/rules classify each.
- Worker executes SELL legs before BUY within a tweet.
- Live submit / fail call `AlertService` with dashboard deep links + higher failure priority.
- Dashboard shows all legs, per-leg correct+execute, add-missing-leg, and admin action hub.

---

## Phase 1 scope

### 1A. Show every leg

- Tweet card lists all parsed signals (action, ticker, rejection, trade status).
- Multi-leg badge (`2 legs`, etc.).

### 1B. Per-leg correct + re-execute

- Per-leg Wrong → pick correct action (BUY / SELL / IGNORE / WATCH).
- Writes `tweet_labels` for retrain.
- If action is BUY/SELL: run the same risk + order path for that leg (live when live trading is on), using **GTC** so after-hours / 23/5 can still fill.
- Undo label without automatically undoing a live fill (cancel/revert is separate / manual unless we add it later).

### 1C. Add missing leg

- UI to add ticker + action (+ optional allocation % / sell fraction) when a cashtag was dropped or never parsed.
- Creates a `ParsedSignal` (or equivalent) + label, and offers **Execute now** under the same market-hours rule as 1B.
- Lets you at least see the gap and place manually if you decline execute.

### 1D. Parser hardening + sells-first

- Golden test for the QCOM/GOOGL tweet.
- Segment boundaries for sold/opened, trim/add, swap language.
- Never share one action across mixed local verbs.
- Worker: within one tweet, execute **SELL legs first**, then BUY/WATCH.
- Persist / surface ignored cashtag legs where possible so they appear for labeling.

### 1E. Admin action hub (top of dashboard)

Central strip/panel high on the dashboard for time-sensitive operator work, e.g.:

- Failed live orders (retry / open tweet / mark handled)
- Multi-leg tweets with a failed or missing leg
- Signals `needs_review` / low confidence on trade-header posts
- Pending RH reauth (`prompt_ready` / `code_needed`) — deep link to existing confirm/SMS controls
- Optional: recent live submits awaiting fill confirmation

Each item: short reason, ticker/action, age, primary button (Fix leg / Retry / Confirm RH / Open tweet).

### 1F. Notifications (phone + anywhere Tailscale reaches)

Reuse existing **ntfy** webhook (already how Robinhood / feed alerts reach the phone):

- Ensure **trade submitted** and **trade failed** fire reliably with clear text (ticker, action, $ amount, error).
- Raise priority for **failures** (and optionally multi-leg partial failure).
- Include a short deep-link hint (Tailscale hostname / LAN URL to dashboard admin hub) in the message body so any device on Tailscale can open the hub.
- New event types as needed: `multi_leg_partial_failure`, `admin_action_needed` (deduped).

No new push vendor required unless ntfy delivery is insufficient.

### 1G. Retrain

- After per-leg labels + golden cases land, retrain action classifier and commit the new model in this phase’s PR(s).

### Phase 1 done when

- QCOM/GOOGL-style alerts parse to two correct legs; sells run before buys.
- Dashboard shows all legs; per-leg correct + optional live re-place; add-missing-leg works.
- Admin hub surfaces failures / partial multi-legs / reauth.
- ntfy alerts for live submit + fail are trustworthy and actionable.
- Retrain committed; tests green.

---

## Phase 2 — Stop-loss (after Phase 1 merges + restart)

Two distinct tweet moments (do not conflate):

1. **Place stop** — author sets a stop (“stop loss set at $224.50 on $COHR”). Bot places a Robinhood **stop** order (paper until live gate is on). Size/fraction is parsed here and baked into that order.
2. **Stopped out** — author reports the stop already filled (“stopped out of $COHR”). Usually **informational**: RH already executed the resting stop. Bot should sync/record fill state for the open stop we placed, not fire a new market sell. If we never placed a stop, surface in admin hub (missing stop / unmatched fill).

### Decisions locked (2026-12-02)

| Topic | Decision |
|---|---|
| Primary executable event | **Setup / place-stop** tweets (not “stopped out”) |
| “Stopped out” tweets | Sync + hub if unmatched; do **not** treat as a fresh sell to place |
| Size | Parse fraction / % when present; otherwise full remaining position at place-time |
| Trade header required | **Yes** — almost never act without 🚨Trade🚨 / Trade header |
| Paper vs live | **Paper until** explicit live setting flip |
| Broker | Native Robinhood stop-loss order APIs (`robin_stocks` stop helpers) |
| Dashboard | Wrong / correct **STOP_LOSS** as a leg action; admin hub for low-confidence / unmatched stops |

### Phase 2 build sketch

- New `SignalAction.STOP_LOSS` (or keep action + `order_type=stop` metadata — TBD in impl).
- Parser: promote `is_stop_loss_setup` from IGNORE → `STOP_LOSS` with ticker + stop price (+ optional fraction).
- Separate detector for “stopped out” → status sync / hub, not place.
- Paper broker path records resting stop; live path calls RH stop order with GTC (align with Phase 1 TIF).
- Dashboard: STOP_LOSS on Wrong / Add leg; admin hub items for needs-review stops + stopped-out without open stop.
- Setting: `enable_live_stop_orders` (or similar) default false.

### Remaining Phase 2 questions

1. **Stop vs stop-limit:** When the tweet only says “stop at $X”, place a **stop-market** or **stop-limit** (and if limit, what offset from stop)?
2. **Stopped-out with no prior bot stop:** Hub-only, or also place nothing and just label for training?
3. **Cancel / replace:** If CK moves a stop (“stop raised to $Y”), cancel+replace the resting RH order, or leave the old one?
4. **Branching:** Start Phase 2 on a new branch after PR #10 merges, or stack on `cursor/complex-orders-paper-2dee` now?

---

## Phase 3 — Inventory-driven next types

Cluster `needs_review` / low confidence / IGNORE trade-like / feedback mismatches, then choose options / stop-limit / etc.
