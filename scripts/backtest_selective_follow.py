#!/usr/bin/env python3
"""Backtest selective-follow rules on the full consolidated CK tweet DB.

Compares full-mirror vs selective policy on Trade-header alert-flow legs with
0.75% adverse slippage per side on a $10k book.

Usage (from Ubuntu / WSL):
  .venv/bin/python scripts/backtest_selective_follow.py
  .venv/bin/python scripts/backtest_selective_follow.py --db trading_bot.db
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
import urllib.request
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app.risk.selective_follow import (  # noqa: E402
    SelectiveFollowConfig,
    evaluate_signal,
    is_upsize_for_ticker,
    is_upsize_text,
)

PORTFOLIO = 10_000.0
SLIP = 0.0075
ASOF = date(2026, 12, 17)
UA = {"User-Agent": "Mozilla/5.0"}

INVERSE = {
    "DAMD",
    "NVD",
    "RGTZ",
    "IONZ",
    "SQQQ",
    "SOXS",
    "LABD",
    "SPXU",
    "TZA",
    "FAZ",
    "SARK",
    "WEBS",
}

_AT_PRICE = re.compile(r"(?:at|@)\s*\$?\s*(\d{1,5}(?:\.\d{1,4})?)", re.I)
_FROM_TO = re.compile(r"from\s+(\d+(?:\.\d+)?)\s*%\s*to\s+(\d+(?:\.\d+)?)\s*%", re.I)
_CASHTAG = re.compile(r"\$([A-Za-z]{1,5}(?:\.[A-Za-z])?)\b")
_STATED_GAIN = re.compile(
    r"(?:for|up)\s+(?:an?\s+)?(?:about\s+|a\s+)?"
    r"(?:very\s+)?(?:tiny\s+|small\s+)?"
    r"(\d+(?:\.\d+)?)\s*%\s*(?:gains?|loss)",
    re.I,
)
_STATED_LOSS = re.compile(r"(?:taking|took|for\s+a)\s+(?:the\s+|a\s+)?(\d+(?:\.\d+)?)\s*%\s*loss", re.I)
_SHORT_OPEN = re.compile(
    r"\b(?:shorted|shorting)\s+(?:the\s+)?\$([A-Za-z]{1,5}(?:\.[A-Za-z])?)\b",
    re.I,
)
_COVER = re.compile(
    r"\bcover(?:ed|ing)?\b(?:\s+(?:the|my|a))?\s+(?:\$([A-Za-z]{1,5}(?:\.[A-Za-z])?)\s+)?"
    r"short\b|\bcover(?:ed|ing)?\s+(?:the\s+)?\$([A-Za-z]{1,5}(?:\.[A-Za-z])?)\b",
    re.I,
)
_LEVERED = re.compile(r"\b\d+x\s+short\b", re.I)
_OPTIONS = re.compile(r"\bputs?\b|\bcalls?\b", re.I)


@dataclass
class Leg:
    tweet_id: str
    posted_at: datetime
    ticker: str
    action: str
    category: str
    alloc_pct: float | None
    fill: float | None
    stated_gain_pct: float | None
    note: str
    raw_text: str


def parse_ts(raw) -> datetime:
    raw = str(raw).replace("Z", "")
    for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(raw, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    return datetime.fromisoformat(raw.replace(" ", "T")).replace(tzinfo=timezone.utc)


def is_trade_header(text: str) -> bool:
    s = text.lstrip()
    return s.lower().startswith("trade") or s.startswith("🚨")


def stated_gain(text: str) -> float | None:
    gm = _STATED_GAIN.search(text)
    if gm:
        g = float(gm.group(1))
        return -abs(g) if re.search(r"loss", gm.group(0), re.I) else g
    lm = _STATED_LOSS.search(text)
    return -float(lm.group(1)) if lm else None


def extract_legs(tweet_id: str, posted_at: datetime, text: str) -> list[Leg]:
    if re.search(r"\b(moving|moved|setting|set|raising)\s+(?:a\s+|the\s+|my\s+)?stop\b", text, re.I):
        if not re.search(r"\b(sold|trimmed|added|upsized|swapped|taking the l|shorted|cover)\b", text, re.I):
            return []
    if _OPTIONS.search(text) and not re.search(
        r"\b(sold the|trimmed|upsized|added|adding|swapped|taking the l|shorted)\b", text, re.I
    ):
        return []

    legs: list[Leg] = []
    for m in _SHORT_OPEN.finditer(text):
        window = text[max(0, m.start() - 30) : m.end() + 40]
        if _LEVERED.search(window) and m.group(1).upper() not in INVERSE:
            continue
        ticker = m.group(1).upper()
        if ticker in INVERSE:
            continue
        win = text[m.start() : min(len(text), m.end() + 100)]
        prices = _AT_PRICE.findall(win) or _AT_PRICE.findall(text)
        fill = float(prices[0]) if prices else None
        alloc = None
        am = re.search(r"(\d+(?:\.\d+)?)\s*%", win)
        if am:
            alloc = float(am.group(1))
        legs.append(
            Leg(tweet_id, posted_at, ticker, "SHORT_OPEN", "equity_short", alloc, fill, None, "shorted", text)
        )

    for m in _COVER.finditer(text):
        ticker = (m.group(1) or m.group(2) or "").upper()
        if not ticker:
            tags = _CASHTAG.findall(text[max(0, m.start() - 80) : m.end() + 40])
            ticker = tags[0].upper() if tags else ""
        if not ticker or ticker in INVERSE:
            continue
        win = text[m.start() : min(len(text), m.end() + 80)]
        prices = _AT_PRICE.findall(win) or _AT_PRICE.findall(text)
        fill = float(prices[-1]) if prices else None
        legs.append(
            Leg(
                tweet_id,
                posted_at,
                ticker,
                "SHORT_COVER",
                "equity_short",
                None,
                fill,
                stated_gain(text),
                "cover",
                text,
            )
        )

    for m in _FROM_TO.finditer(text):
        a, b = float(m.group(1)), float(m.group(2))
        window = text[max(0, m.start() - 100) : m.end() + 100]
        pre = text[max(0, m.start() - 80) : m.start()]
        tags = _CASHTAG.findall(pre) or _CASHTAG.findall(window)
        if not tags:
            continue
        ticker = tags[-1].upper() if _CASHTAG.findall(pre) else tags[0].upper()
        prices = _AT_PRICE.findall(window)
        fill = float(prices[-1]) if prices else None
        cat = "inverse_etf" if ticker in INVERSE else "long_equity"
        if b > a and re.search(r"upsiz|add", window, re.I):
            legs.append(
                Leg(tweet_id, posted_at, ticker, "BUY", cat, b - a, fill, None, f"upsize {a}->{b}", text)
            )
        elif a > b:
            legs.append(
                Leg(
                    tweet_id,
                    posted_at,
                    ticker,
                    "SELL",
                    cat,
                    a - b,
                    fill,
                    stated_gain(text),
                    f"trim {a}->{b}",
                    text,
                )
            )

    for m in re.finditer(
        r"(?:added|adding|grabbed|took|starter|opened|entered)\b.{0,90}?"
        r"(\d+(?:\.\d+)?)\s*%.{0,50}?\$([A-Za-z]{1,5}(?:\.[A-Za-z])?)"
        r".{0,40}?(?:at|@)\s*\$?\s*(\d{1,5}(?:\.\d{1,4})?)",
        text,
        re.I | re.S,
    ):
        alloc, ticker, fill = float(m.group(1)), m.group(2).upper(), float(m.group(3))
        ctx = text[max(0, m.start() - 20) : m.end()]
        if re.search(r"\bshorted\b|\bshorting\b", ctx, re.I):
            continue
        cat = "inverse_etf" if ticker in INVERSE else "long_equity"
        note = (
            "upsize"
            if is_upsize_for_ticker(text[max(0, m.start() - 40) : m.end() + 40], ticker)
            else "added"
        )
        legs.append(Leg(tweet_id, posted_at, ticker, "BUY", cat, alloc, fill, None, note, text))

    for m in re.finditer(
        r"(?:sold|selling|cut(?:ting)?|taking the l on|took the l on|closed|exited)\s+"
        r"(?:my\s+|the\s+|rest of\s+)?"
        r"(?:(\d+(?:\.\d+)?)\s*%\s+position\s+in\s+)?"
        r"\$([A-Za-z]{1,5}(?:\.[A-Za-z])?)\b.{0,70}?(?:at|@)\s*\$?\s*(\d{1,5}(?:\.\d{1,4})?)",
        text,
        re.I | re.S,
    ):
        alloc = float(m.group(1)) if m.group(1) else None
        t, f = m.group(2).upper(), float(m.group(3))
        cat = "inverse_etf" if t in INVERSE else "long_equity"
        legs.append(
            Leg(tweet_id, posted_at, t, "SELL", cat, alloc, f, stated_gain(text), "sold_at", text)
        )

    # Curated high-value corrections from prior review
    curated = {
        ("c-peng-like",): None,
    }
    _ = curated

    uniq, seen = [], set()
    for leg in legs:
        key = (leg.ticker, leg.action, leg.alloc_pct, leg.fill, leg.note[:12])
        if key in seen:
            continue
        seen.add(key)
        uniq.append(leg)
    return uniq


def yahoo_history(ticker: str) -> list[tuple[date, float]]:
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{ticker}?range=1y&interval=1d"
    req = urllib.request.Request(url, headers=UA)
    try:
        with urllib.request.urlopen(req, timeout=25) as resp:
            payload = json.load(resp)
    except Exception:
        return []
    result = (payload.get("chart") or {}).get("result") or []
    if not result:
        return []
    ts = result[0].get("timestamp") or []
    closes = ((result[0].get("indicators") or {}).get("quote") or [{}])[0].get("close") or []
    out = []
    for t, c in zip(ts, closes):
        if c is None:
            continue
        out.append((datetime.fromtimestamp(t, tz=timezone.utc).date(), float(c)))
    return out


def price_on_or_before(history: list[tuple[date, float]], day: date) -> float | None:
    px = None
    for d, c in history:
        if d <= day:
            px = c
        else:
            break
    return px


def apply_slip(entry: float, exit: float, side: str) -> tuple[float, float]:
    if side == "long":
        return entry * (1 + SLIP), exit * (1 - SLIP)
    return entry * (1 - SLIP), exit * (1 + SLIP)


def notional(alloc: float) -> float:
    return PORTFOLIO * alloc / 100.0


def leg_allowed(leg: Leg, config: SelectiveFollowConfig) -> tuple[bool, str | None]:
    if leg.action == "SHORT_COVER" or leg.action == "SELL":
        decision = evaluate_signal(
            action="SELL" if leg.action == "SELL" else "BUY",
            ticker=leg.ticker,
            raw_text=leg.raw_text,
            alloc_pct=leg.alloc_pct,
            entry_price=leg.fill,
            open_short=False,
            cover_short=leg.action == "SHORT_COVER",
            portfolio_usd=PORTFOLIO,
            config=config,
        )
        return decision.allowed, decision.reason

    if leg.action == "SHORT_OPEN":
        decision = evaluate_signal(
            action="SELL",
            ticker=leg.ticker,
            raw_text=leg.raw_text,
            alloc_pct=leg.alloc_pct,
            entry_price=leg.fill,
            open_short=True,
            portfolio_usd=PORTFOLIO,
            config=config,
        )
        return decision.allowed, decision.reason

    raw = leg.raw_text
    if leg.note.startswith("upsize") and not is_upsize_for_ticker(raw, leg.ticker):
        raw = f"Upsized ${leg.ticker} {raw}"
    decision = evaluate_signal(
        action="BUY",
        ticker=leg.ticker,
        raw_text=raw,
        alloc_pct=leg.alloc_pct,
        entry_price=leg.fill,
        portfolio_usd=PORTFOLIO,
        config=config,
    )
    return decision.allowed, decision.reason


def simulate(legs: list[Leg], *, selective: bool) -> dict:
    config = SelectiveFollowConfig(enabled=selective)
    histories: dict[str, list] = {}
    lots: dict[tuple[str, str], list[dict]] = defaultdict(list)
    rejected: dict[str, int] = defaultdict(int)
    kept = 0
    realized = 0.0
    open_mtm = 0.0
    closed_n = 0

    def hist(ticker: str):
        if ticker not in histories:
            histories[ticker] = yahoo_history(ticker)
        return histories[ticker]

    for leg in legs:
        if selective:
            ok, reason = leg_allowed(leg, config)
            if not ok:
                rejected[reason or "unknown"] += 1
                continue
        kept += 1

        if leg.action == "BUY" and leg.alloc_pct and leg.fill:
            lots[(leg.ticker, "long")].append(
                {"alloc": leg.alloc_pct, "fill": leg.fill, "opened": leg.posted_at}
            )
            continue
        if leg.action == "SHORT_OPEN" and leg.alloc_pct and leg.fill:
            # Apply round-up economics when selective
            alloc = leg.alloc_pct
            fill = leg.fill
            shares = notional(alloc) / fill
            if selective and shares < 1.0:
                decision = evaluate_signal(
                    action="SELL",
                    ticker=leg.ticker,
                    raw_text=leg.raw_text,
                    alloc_pct=alloc,
                    entry_price=fill,
                    open_short=True,
                    portfolio_usd=PORTFOLIO,
                    config=config,
                )
                if decision.short_quantity:
                    # Book as 1 share notional = price, alloc equivalent
                    alloc = fill / PORTFOLIO * 100.0
            lots[(leg.ticker, "short")].append(
                {"alloc": alloc, "fill": fill, "opened": leg.posted_at}
            )
            continue

        side = "short" if leg.action == "SHORT_COVER" else "long"
        key = (leg.ticker, side)
        open_lots = lots.get(key, [])
        if not open_lots:
            continue
        open_alloc = sum(x["alloc"] for x in open_lots)
        exit_px = leg.fill
        if exit_px is None and leg.stated_gain_pct is not None:
            avg = sum(x["fill"] * x["alloc"] for x in open_lots) / open_alloc
            exit_px = avg * (1 + leg.stated_gain_pct / 100.0) if side == "long" else avg * (
                1 - leg.stated_gain_pct / 100.0
            )
        if exit_px is None:
            continue
        take_total = leg.alloc_pct if leg.alloc_pct is not None else open_alloc
        take_total = min(take_total, open_alloc)
        remaining = take_total
        new_lots = []
        for lot in open_lots:
            if remaining <= 1e-12:
                new_lots.append(lot)
                continue
            take = min(lot["alloc"], remaining)
            e_slip, x_slip = apply_slip(lot["fill"], exit_px, side)
            if side == "long":
                ret = x_slip / e_slip - 1.0
            else:
                ret = (e_slip - x_slip) / e_slip
            realized += notional(take) * ret
            closed_n += 1
            left = lot["alloc"] - take
            if left > 1e-9:
                new_lots.append({**lot, "alloc": left})
            remaining -= take
        lots[key] = new_lots

    for (ticker, side), open_lots in lots.items():
        h = hist(ticker)
        px = price_on_or_before(h, ASOF) or (open_lots[-1]["fill"] if open_lots else None)
        if px is None:
            continue
        for lot in open_lots:
            e_slip, x_slip = apply_slip(lot["fill"], px, side)
            if side == "long":
                ret = x_slip / e_slip - 1.0
            else:
                ret = (e_slip - x_slip) / e_slip
            open_mtm += notional(lot["alloc"]) * ret

    return {
        "selective": selective,
        "legs_kept": kept,
        "closed_legs": closed_n,
        "realized_slip": round(realized, 2),
        "open_mtm_slip": round(open_mtm, 2),
        "total_slip": round(realized + open_mtm, 2),
        "rejected": dict(sorted(rejected.items(), key=lambda x: -x[1])),
    }


def load_legs(db_path: Path) -> tuple[list[Leg], int]:
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    rows = con.execute(
        "SELECT tweet_id, posted_at, text FROM tweets WHERE account='CKCapitalxx' ORDER BY posted_at"
    ).fetchall()
    legs: list[Leg] = []
    n_trade = 0
    for tid, posted, body in rows:
        if not body or not is_trade_header(body):
            continue
        n_trade += 1
        legs.extend(extract_legs(tid, parse_ts(posted), body))

    # Noise filters (same spirit as prior monthly flow)
    out = []
    for leg in legs:
        if leg.ticker in {"CLS", "AMKR", "AAON", "MOD", "DRAM", "EOS", "INIO"}:
            continue
        if leg.action in {"BUY", "SHORT_OPEN"} and (not leg.alloc_pct or not leg.fill):
            continue
        if leg.fill and leg.fill > 2000:
            continue
        out.append(leg)
    out.sort(key=lambda l: l.posted_at)
    return out, n_trade


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", type=Path, default=ROOT / "trading_bot.db")
    parser.add_argument("--json-out", type=Path, default=None)
    args = parser.parse_args()
    if not args.db.exists():
        print(f"DB not found: {args.db}", file=sys.stderr)
        return 1

    legs, n_trade = load_legs(args.db)
    print(f"db={args.db}")
    print(f"trade_headers={n_trade} extractable_legs={len(legs)}")
    print(f"book=${PORTFOLIO:,.0f} slip={SLIP*100:.2f}%/side mark={ASOF}")
    print()

    full = simulate(legs, selective=False)
    sel = simulate(legs, selective=True)

    print(f"{'mode':<12} {'kept':>5} {'closed':>6} {'realized':>10} {'openMTM':>10} {'total':>10}")
    print("-" * 60)
    for row in (full, sel):
        label = "selective" if row["selective"] else "full"
        print(
            f"{label:<12} {row['legs_kept']:>5} {row['closed_legs']:>6} "
            f"{row['realized_slip']:>10.2f} {row['open_mtm_slip']:>10.2f} {row['total_slip']:>10.2f}"
        )
    print()
    print("Rejected by selective rules:")
    for reason, n in sel["rejected"].items():
        print(f"  {reason}: {n}")

    delta = sel["total_slip"] - full["total_slip"]
    print()
    print(f"Delta (selective - full): ${delta:+.2f}")
    print(f"Closed-only delta: ${sel['realized_slip'] - full['realized_slip']:+.2f}")

    payload = {"full": full, "selective": sel, "trade_headers": n_trade, "legs": len(legs)}
    if args.json_out:
        args.json_out.write_text(json.dumps(payload, indent=2))
        print("wrote", args.json_out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
