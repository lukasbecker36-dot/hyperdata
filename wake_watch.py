#!/usr/bin/env python3
"""
Wake-up watch -- alert (never trade) when an old, previously-spiked Aster coin starts
to look like AIN did hours before its 26 Oct 2026 run, then report what happened.

AIN, 26 Oct: price flat, but funding climbed from the +11%/yr default to +48-69%/yr
and MEXC spot offers within 5% thinned to ~2/3 of normal, hours before a 3.6x day.
Open interest and the scam score only moved after the price did. Requiring all of

    funding now > +30%/yr AND its last-4h average >= 25 points above its own
      baseline (median of the prints 12-36h earlier)       longs paying more
    MEXC ask depth within 5% <= 70% of its own 24h median   offers thinning
    |price change over 6h| < 10%                            not moved yet
    a +50% day within the last 30 days                      a spiker
    listed >= 60 days                                       old, "dead" coin

picked 4 coins in the first three days of logs: AIN (+262% within 24h), ARIA (+21%),
SIREN and BR (flat); $100 each made +$279. That filter was drawn while looking at AIN,
so it proves nothing yet. This collects the out-of-sample cases: each match is alerted
once (re-arm 72h), reported at 24h and 72h, and appended to wake_watch_results.csv;
the 72h report and /wake carry the running hit rate.

Variants are tagged on every alert and tallied separately (tags only, so they are scored
on the same cases): "flat" = price within +-5% of 6h ago (the first live alerts often fired
after a small run-up), "liquid" = Aster 24h volume >= $50k (on near-dead books thin MEXC
offers just mean nobody is quoting), "carry" = 72h mean funding +13-30%/yr.

CARRY RULE (silent paper trades, no Telegram per signal; tally in /wake and carry_results.csv):
the one timing-free tilt that held up in backtests -- old spiker (+50% day in 30d, listed >= 60d),
price within +-10% of 6h ago, not down > 3.7% over 24h, 72h mean funding +13-30%/yr.
Long $100, TP +100% / SL -25% / 72h. Each trade is tagged "low" (72h funding +13-16%) and
"nosqueeze" (30d peak funding < +100%/yr, one Aster API call per new trade); both are tallied.
Binance 2023-26: +1.9%/trade (90% CI +1.0..+2.8, 1,926 signals); Aster May-Oct 26: +2.4%.
Negative 3-day funding did the opposite (-1.0%). No hour-scale wake-up timing tell was found.
A second book, "carry14", takes the same entries with a 14-day hold, SL -50%, TP +100% (backtest with
1% stop slippage, fees and funding: Binance 2023-26 +4.8%/trade, Aster +6.3%; the -50% stop leaves
room for only ~1.5x leverage). Tallied in /carry and carry14_results.csv.

FUNDING-MOMENTUM BOOK "fund50" (silent paper lots, /fund and fund50_results.csv): long any Aster coin perp
whose 72h mean funding is >= +50%/yr (longs crowding in and paying up), listed >= 60d, Aster 24h volume
>= $1M. A $100 lot per coin per day while it qualifies (so a coin that keeps qualifying builds up), each
held 7 days, stop -40%, no take-profit. Funding paid is accrued every sweep. Binance 2022-26 incl. 347
delisted perps: +56-59%/yr on capital, Sharpe 0.9, worst drawdown -57%; per lot +0.9% mean but -3.8%
median, 40% win -- a few long runners pay for many small losers, which is why take-profits (+25..100%)
and stops tighter than -30% each cut the return by half or more. Almost all of it came in 2024-26.

DATA: the basis-trade engine's hourly scam-screen logs (SCAM_LOG_DIR, default
/opt/basis-trade/output/scam_log_YYYYMMDD.csv[.gz]) -- funding, MEXC depth bands, marks,
30d best day and listing age for every Aster coin perp. Read-only; if that engine stops,
this goes quiet. Highs/lows are the hourly marks the sweeps saw.

  python3 wake_watch.py --datadir ./wakewatch            # run (Telegram via telegram_notify)
  python3 wake_watch.py --datadir ./wakewatch --once     # process the latest sweep and exit
"""
import argparse
import csv
import gzip
import itertools
import json
import os
import statistics
import time
from pathlib import Path

import telegram_notify as tg

HOUR_MS = 3_600_000
LOG_DIR = Path(os.environ.get("SCAM_LOG_DIR", "/opt/basis-trade/output"))
FUND_MIN = 0.30          # funding now above +30%/yr (longs paying)
FUND_RISE = 0.25         # last-4h avg >= 25 points above its 12-36h-ago median
ASK_RATIO = 0.70         # MEXC ask depth within 5% <= 70% of its 24h median
MAX_MOVE = 0.10          # price within +-10% of 6h ago
PRIOR_SPIKE = 0.50       # a +50% day in the last 30 days
MIN_AGE_DAYS = 60.0
REARM_HOURS = 72.0
# Alerts the filter was drawn from: kept in wake_watch_results.csv but left out of the tally.
IN_SAMPLE = {("AINUSDT", 1793234285572)}     # AIN 26 Oct 2026, the run the filter was built on
FLAT_MOVE = 0.05         # variant "flat": price within +-5% of 6h ago
LIQUID_VOL = 50_000.0    # variant "liquid": Aster 24h volume >= $50k
CARRY_LO, CARRY_HI = 0.13, 0.30   # variant / paper rule "carry": 72h mean funding in this band (%/yr as fraction)
CARRY_TP, CARRY_SL, CARRY_HOURS = 1.0, 0.25, 72.0
# paper books on the carry entries: state key -> exits, results file, and what /carry shows
CARRY_BOOKS = {
    "carry": dict(tp=CARRY_TP, sl=CARRY_SL, hours=CARRY_HOURS, file="carry_results.csv",
                  exits="TP +100% / SL −25% / 72h", leverage=4.0, cost=0.0022,      # fees 0.08% + funding ~0.14%
                  backtest="≈ +2.7%/trade net, ≈ +5-10%/month on $600 at 4x; needs ~100 trades to judge"),
    "carry14": dict(tp=1.0, sl=0.50, hours=336.0, file="carry14_results.csv",
                    exits="TP +100% / SL −50% / 14d", leverage=1.5, cost=0.008,      # fees 0.08% + funding ~0.7%
                    backtest="Binance +4.8%/trade, Aster +6.3% net (1% stop slippage); ~1.5x max at a −50% stop"),
}
CARRY_MIN_RET24 = -0.037          # filter: not falling over the last 24h (better in all 3 backtest samples)
CARRY_LOW_FUND = 0.16             # tag "low": 72h funding +13-16%/yr, just above the default
CARRY_SQUEEZE = 1.0               # tag "nosqueeze": peak funding over 30d below +100%/yr
FUND50_MIN = 0.50                 # fund50 book: 72h mean funding >= +50%/yr
FUND50_MIN_VOL = 1_000_000.0      # Aster 24h volume
FUND50_HOURS, FUND50_SL = 168.0, 0.40
FUND50_REBUY_HOURS = 24.0         # one new lot per coin per day while it qualifies
FUND50_STALE_HOURS = 48.0         # no mark for this long (delisted / dropped from the sweep): close at the last mark
FUND50_COST = 0.002               # fees, 0.1% a side (backtest assumption)
# The carry (3d, 14d) and fund50 paper books were switched off on 18 Nov 2026: carry 3d -$153 over 43 trades
# against a +2.7%/trade backtest, fund50 -$494 over 31 lots, both long-alt bets losing together. Their code and
# results files are kept; True turns them back on (tests do).
PAPER_BOOKS = False
ASTER_API = "https://fapi.asterdex.com/fapi/v1/"
HISTORY_HOURS = 76.0     # enough for the 72h funding mean
RESULT_COLS = ["signal_ms", "symbol", "entry", "max_24h", "min_24h", "ret_24h",
               "max_72h", "min_72h", "ret_72h", "flat", "liquid", "carry"]
CARRY_COLS = ["signal_ms", "symbol", "entry", "fund72", "exit_ms", "ret", "reason", "max", "min",
              "ret24", "fund_hi30", "low", "nosqueeze"]
FUND50_COLS = ["signal_ms", "symbol", "entry", "fund72", "vol", "exit_ms", "ret", "funding", "reason", "max", "min"]


def _num(v):
    try:
        return float(v) if v not in ("", None) else None
    except ValueError:
        return None


def load_history(now_ms, hours=HISTORY_HOURS, log_dir=None):
    """symbol -> sweep rows from the last `hours`, oldest first."""
    log_dir = Path(log_dir or LOG_DIR)
    since = now_ms - hours * HOUR_MS
    days = {time.strftime("%Y%m%d", time.gmtime(t / 1000))
            for t in range(int(since), int(now_ms) + 86_400_000, 86_400_000) if t <= now_ms}
    days.add(time.strftime("%Y%m%d", time.gmtime(now_ms / 1000)))
    hist = {}
    for day in sorted(days):
        for path in (log_dir / f"scam_log_{day}.csv", log_dir / f"scam_log_{day}.csv.gz"):
            if not path.exists():
                continue
            opener = gzip.open if path.suffix == ".gz" else open
            with opener(path, "rt", newline="", encoding="utf-8", errors="replace") as f:   # CJK tickers
                for r in csv.DictReader(f):
                    ts = _num(r.get("ts_ms"))
                    if ts is None or ts < since or ts > now_ms:
                        continue
                    hist.setdefault(r["symbol"], []).append({
                        "ts": ts, "mark": _num(r.get("mark")), "fund": _num(r.get("funding_apr")),
                        "ask5": _num(r.get("mexc_ask_5pct")), "gain30": _num(r.get("max_day_gain_30d")),
                        "age": _num(r.get("age_days")), "score": _num(r.get("score")),
                        "vol": _num(r.get("perp_volume_usd"))})
    for rows in hist.values():
        rows.sort(key=lambda x: x["ts"])
    return hist


def latest_sweep_ms(log_dir=None):
    """Timestamp of the newest sweep in today's log (or 0)."""
    path = Path(log_dir or LOG_DIR) / f"scam_log_{time.strftime('%Y%m%d', time.gmtime())}.csv"
    if not path.exists():
        return 0
    last = 0
    with open(path, newline="", encoding="utf-8", errors="replace") as f:
        for r in csv.DictReader(f):
            t = _num(r.get("ts_ms"))
            if t and t > last:
                last = t
    return int(last)


def features(rows, now_ms):
    """The filter's inputs at the latest sweep, or None without enough history."""
    if not rows:
        return None
    cur = rows[-1]
    if now_ms - cur["ts"] > 2 * HOUR_MS:
        return None

    def between(lo_h, hi_h, key):
        return [r[key] for r in rows
                if r[key] is not None and now_ms - hi_h * HOUR_MS <= r["ts"] <= now_ms - lo_h * HOUR_MS]

    recent = between(0, 3.5, "fund")
    base = between(12, 36, "fund")
    asks = between(4, 28, "ask5")
    then = [r for r in rows if r["mark"] and abs(r["ts"] - (now_ms - 6 * HOUR_MS)) <= 0.6 * HOUR_MS]
    day = [r for r in rows if r["mark"] and abs(r["ts"] - (now_ms - 24 * HOUR_MS)) <= 0.6 * HOUR_MS]
    if len(base) < 12 or len(asks) < 12 or not recent or not then or not cur["mark"]:
        return None
    med_ask = statistics.median(asks)
    f72 = between(0, 72, "fund")
    return {
        "fund72": statistics.mean(f72) if len(f72) >= 48 else None,
        "ret24": cur["mark"] / day[0]["mark"] - 1 if day else None,
        "fund": cur["fund"], "d_fund": statistics.mean(recent) - statistics.median(base),
        "fund_base": statistics.median(base),
        "ask_ratio": (cur["ask5"] / med_ask) if cur["ask5"] is not None and med_ask > 0 else None,
        "px_chg6": cur["mark"] / then[0]["mark"] - 1, "gain30": cur["gain30"], "age": cur["age"],
        "mark": cur["mark"], "score": cur["score"], "vol": cur.get("vol")}


def matches(f):
    return bool(
        f and f["fund"] is not None and f["ask_ratio"] is not None
        and f["gain30"] is not None and f["age"] is not None
        and f["fund"] > FUND_MIN and f["d_fund"] >= FUND_RISE
        and f["ask_ratio"] <= ASK_RATIO and abs(f["px_chg6"]) < MAX_MOVE
        and f["gain30"] >= PRIOR_SPIKE and f["age"] >= MIN_AGE_DAYS)


def carry_band(f):
    return f.get("fund72") is not None and CARRY_LO <= f["fund72"] < CARRY_HI


def carry_matches(f):
    """The backtested rule (Binance 2023-26 +1.9%/trade, Aster +2.4%, TP+100/SL-25/72h): an old spiker
    that hasn't moved in 6h while longs have paid a steady, mild +13-30%/yr for 3 days.
    Broader than the AIN filter -- it needs none of the funding-jump / thin-offer conditions.
    Plus: not down more than 3.7% over 24h (the weakest third in every backtest sample)."""
    return bool(
        f and carry_band(f) and f["gain30"] is not None and f["age"] is not None
        and abs(f["px_chg6"]) < MAX_MOVE and f["gain30"] >= PRIOR_SPIKE and f["age"] >= MIN_AGE_DAYS
        and f.get("ret24") is not None and f["ret24"] >= CARRY_MIN_RET24)


def fund50_features(rows, now_ms):
    """72h mean funding and the latest mark/age/volume -- no MEXC depth needed (unlike features())."""
    if not rows or now_ms - rows[-1]["ts"] > 2 * HOUR_MS or not rows[-1]["mark"]:
        return None
    f72 = [r["fund"] for r in rows if r["fund"] is not None and r["ts"] >= now_ms - 72 * HOUR_MS]
    cur = rows[-1]
    return {"fund72": statistics.mean(f72) if len(f72) >= 48 else None, "fund": cur["fund"],
            "mark": cur["mark"], "age": cur["age"], "vol": cur["vol"]}


def fund50_matches(f):
    return bool(f and f["fund72"] is not None and f["fund72"] >= FUND50_MIN
                and f["age"] is not None and f["age"] >= MIN_AGE_DAYS
                and f["vol"] is not None and f["vol"] >= FUND50_MIN_VOL)


def fetch_fund_hi30(sym, now_ms):
    """Peak annualised Aster funding over the last 30 days (None if unavailable)."""
    import urllib.parse
    import urllib.request
    try:
        url = (f"{ASTER_API}fundingRate?symbol={urllib.parse.quote(sym)}"
               f"&startTime={int(now_ms - 30 * 86_400_000)}&limit=1000")
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "wake-watch"}), timeout=15) as r:
            rows = json.load(r)
    except Exception:
        return None
    pts = sorted((int(x["fundingTime"]), float(x["fundingRate"])) for x in rows)
    if len(pts) < 10:
        return None
    best = None
    for (t0, _), (t1, rate) in zip(pts, pts[1:]):
        hours = min(8, max(1, round((t1 - t0) / HOUR_MS)))       # Aster mixes 1h/4h/8h intervals
        ann = rate * 8760 / hours
        best = ann if best is None else max(best, ann)
    return best


def carry_tags(x):
    return {"low": x.get("fund72") is not None and x["fund72"] < CARRY_LOW_FUND,
            "nosqueeze": x.get("fund_hi30") is not None and x["fund_hi30"] < CARRY_SQUEEZE}


def variants(f):
    """Which tighter variants this alert also passes."""
    return {"flat": abs(f["px_chg6"]) < FLAT_MOVE,
            "liquid": f.get("vol") is not None and f["vol"] >= LIQUID_VOL,
            "carry": carry_band(f)}


def tags(x):
    return " · ".join(f"{k} {'✓' if x.get(k) else '✗'}" for k in ("flat", "liquid", "carry"))


def _append_csv(path, cols, row):
    """Append a row; if the file has an older header, rewrite it under the new one first."""
    old = []
    if path.exists():
        with open(path, newline="") as f:
            rd = csv.DictReader(f)
            if rd.fieldnames == cols:
                old = None
            else:
                old = list(rd)
    if old is None:
        with open(path, "a", newline="") as f:
            csv.DictWriter(f, fieldnames=cols).writerow(row)
        return
    with open(path, "w", newline="") as f:
        wr = csv.DictWriter(f, fieldnames=cols, restval="")
        wr.writeheader()
        wr.writerows({k: r.get(k, "") for k in cols} for r in old)
        wr.writerow(row)


def _tally(rows):
    mx = [float(r["max_72h"]) for r in rows]
    r72 = [float(r["ret_72h"]) for r in rows]
    r24 = [float(r["ret_24h"]) for r in rows]
    return (f"{len(rows)} completed: {sum(m >= 0.3 for m in mx)} reached +30%, {sum(m >= 1.0 for m in mx)} "
            f"reached +100% within 72h; median 72h {statistics.median(r72):+.0%}. $100 each, "
            f"held 24h: ${100 * sum(r24):+,.0f}, held 72h: ${100 * sum(r72):+,.0f} (before costs)")


class Watch:
    def __init__(self, datadir):
        self.dir = Path(datadir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.state_file = self.dir / "wake_watch.json"
        self.results_file = self.dir / "wake_watch_results.csv"
        self.carry_file = self.dir / CARRY_BOOKS["carry"]["file"]
        self.fund_hi30 = fetch_fund_hi30          # swapped out in tests

    def load_state(self):
        try:
            st = json.loads(self.state_file.read_text())
        except (FileNotFoundError, json.JSONDecodeError):
            st = {}
        st.setdefault("active", {})
        st.setdefault("last_alert", {})
        st.setdefault("last_sweep", 0)
        for book in CARRY_BOOKS:
            st.setdefault(book, {})
        st.setdefault("fund50", {})          # lot id "SYM|signal_ms" -> lot
        st.setdefault("fund50_last", {})     # symbol -> last lot opened
        return st

    def save_state(self, st):
        tmp = self.state_file.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(st, indent=1))
        tmp.replace(self.state_file)

    def results(self):
        try:
            with open(self.results_file, newline="") as f:
                return list(csv.DictReader(f))
        except FileNotFoundError:
            return []

    def stats_line(self):
        allrows = self.results()
        rows = [r for r in allrows if (r["symbol"], int(r["signal_ms"])) not in IN_SAMPLE]
        note = (f" (excl. {len(allrows) - len(rows)} in-sample: the AIN 26 Oct run the filter was built on)"
                if len(rows) < len(allrows) else "")
        if not rows:
            return "no completed watches yet" + note
        out = [_tally(rows) + note]
        for lab, keep in (("flat (±5%/6h)", ("flat",)), ("liquid (≥$50k/day)", ("liquid",)),
                          ("flat+liquid", ("flat", "liquid")), ("carry (3d funding +13-30%)", ("carry",))):
            sub = [r for r in rows if all(r.get(k) == "1" for k in keep)]
            out.append(f"{lab}: " + (_tally(sub) if sub else "none completed"))
        return "\n".join(out)

    def carry_results(self, book="carry"):
        try:
            with open(self.dir / CARRY_BOOKS[book]["file"], newline="") as f:
                return list(csv.DictReader(f))
        except FileNotFoundError:
            return []

    def books_line(self, st=None):
        """One line per paper book for /wake; the detail lives in /carry and /fund."""
        st = st or self.load_state()
        out = ["<b>Paper books</b> (details: /carry, /fund)"]
        for book, lab in (("carry", "carry 3d"), ("carry14", "carry 14d")):
            rows = self.carry_results(book)
            closed = (f"{len(rows)} closed ${100 * sum(float(x['ret']) for x in rows):+,.0f} before costs"
                      if rows else "none closed")
            out.append(f"• {lab}: {len(st[book])} open, {closed}")
        rows = self.fund50_results()
        net = sum(float(x["ret"]) - float(x["funding"]) - FUND50_COST for x in rows)
        out.append(f"• fund: {len(st['fund50'])} lots open, "
                   + (f"{len(rows)} closed ${100 * net:+,.0f} net" if rows else "none closed"))
        return "\n".join(out)

    def carry_report(self, now_ms=None, capital=600.0, book="carry"):
        """/carry: one book's paper P&L -- open trades, closed tally, the return on capital at the
        book's leverage, each tag, and the last few exits. The book's `cost` = fees + funding per trade."""
        now_ms = now_ms or time.time() * 1000
        cfg = CARRY_BOOKS[book]
        leverage, cost, hold = cfg["leverage"], cfg["cost"], cfg["hours"]
        st = self.load_state()
        open_, rows = st[book], self.carry_results(book)
        margin = 100 / leverage
        lines = [f"<b>Carry rule{' — 14-day hold' if book == 'carry14' else ''}</b> (paper) — old spiker, flat 6h, "
                 "not falling 24h, 3d funding +13-30%/yr\n"
                 f"$100 each · {cfg['exits']} · {leverage:g}x = ${margin:.0f} margin, ${capital:,.0f} capital"]
        unreal = sum(100 * (x["last"] / x["entry"] - 1) for x in open_.values())
        lines.append(f"\n<b>Open: {len(open_)}</b> · unrealised ${unreal:+,.0f}")
        for s, x in sorted(open_.items(), key=lambda kv: kv[1]["ts"]):
            tg_ = "".join(f" · {k}" for k, v in carry_tags(x).items() if v)
            lines.append(f"• {s.replace('USDT', '')}: {(now_ms - x['ts']) / HOUR_MS:.0f}h, {x['last'] / x['entry'] - 1:+.1%} "
                         f"(max {x['hi'] / x['entry'] - 1:+.0%}, min {x['lo'] / x['entry'] - 1:+.0%}){tg_}")
        if not rows:
            lines.append(f"\n<b>Closed: none yet</b> — first exits within {hold / 24:.0f}d of the first trades")
            return "\n".join(lines)
        r = [float(x["ret"]) for x in rows]
        gross, net = 100 * sum(r), 100 * sum(r) - 100 * cost * len(r)
        # most positions ever open at once, for the margin actually needed
        ev = sorted([(int(x["signal_ms"]), 1) for x in rows] + [(int(x["exit_ms"]), -1) for x in rows]
                    + [(int(x["ts"]), 1) for x in open_.values()])
        peak = max(itertools.accumulate(d for _, d in ev))
        first = min(int(x["signal_ms"]) for x in rows)
        days = max((now_ms - first) / 86_400_000, 1)
        lines += [f"\n<b>Closed: {len(r)}</b> since {time.strftime('%d %b', time.gmtime(first / 1000))} "
                  f"({days:.0f}d) · win rate {sum(v > 0 for v in r) / len(r):.0%}",
                  f"P&L ${gross:+,.0f} gross · <b>${net:+,.0f} net</b> (≈{cost:.2%}/trade fees+funding)",
                  f"per trade: mean {statistics.mean(r):+.1%}, median {statistics.median(r):+.1%} · "
                  f"+100%: {sum(x['reason'] == 'tp' for x in rows)}, stopped: {sum(x['reason'] == 'sl' for x in rows)}, "
                  f"{hold / 24:.0f}d exit: {sum(x['reason'] == 'time' for x in rows)}",
                  f"{leverage:g}x on ${capital:,.0f}: net {net / capital:+.0%} ({net / capital * 30 / days:+.0%}/month), "
                  f"incl. unrealised {(net + unreal) / capital:+.0%} · peak open {peak} = ${peak * margin:,.0f} margin",
                  f"<i>backtest: {cfg['backtest']}</i>"]
        for lab, k in (("funding +13-16%", "low"), ("no 30d squeeze", "nosqueeze")):
            sub = [float(x["ret"]) for x in rows if x.get(k) == "1"]
            lines.append(f"{lab}: " + (f"{len(sub)} closed, ${100 * sum(sub) - 100 * cost * len(sub):+,.0f} net, "
                                       f"mean {statistics.mean(sub):+.1%}" if sub else "none closed"))
        lines.append("\n<b>Last exits</b>")
        for x in sorted(rows, key=lambda x: int(x["exit_ms"]))[-6:][::-1]:
            lines.append(f"• {x['symbol'].replace('USDT', '')} {float(x['ret']):+.1%} ({x['reason']}, "
                         f"{time.strftime('%d %b %H:%M', time.gmtime(int(x['exit_ms']) / 1000))})")
        return "\n".join(lines)

    def _carry_step(self, st, now_ms, hist, marks, book="carry"):
        cfg = CARRY_BOOKS[book]
        for sym, x in list(st[book].items()):
            px = marks.get(sym)
            if px:
                x["hi"], x["lo"], x["last"] = max(x["hi"], px), min(x["lo"], px), px
            ret, reason = x["last"] / x["entry"] - 1, None
            if ret <= -cfg["sl"]:
                ret, reason = -cfg["sl"], "sl"
            elif ret >= cfg["tp"]:
                ret, reason = cfg["tp"], "tp"
            elif now_ms - x["ts"] >= cfg["hours"] * HOUR_MS:
                reason = "time"
            if reason:
                _append_csv(self.dir / cfg["file"], CARRY_COLS, {
                    "signal_ms": int(x["ts"]), "symbol": sym, "entry": f"{x['entry']:.6g}", "fund72": f"{x['fund72']:.4g}",
                    "exit_ms": int(now_ms), "ret": f"{ret:.6g}", "reason": reason,
                    "max": f"{x['hi'] / x['entry'] - 1:.6g}", "min": f"{x['lo'] / x['entry'] - 1:.6g}",
                    "ret24": "" if x.get("ret24") is None else f"{x['ret24']:.4g}",
                    "fund_hi30": "" if x.get("fund_hi30") is None else f"{x['fund_hi30']:.4g}",
                    **{k: int(v) for k, v in carry_tags(x).items()}})
                del st[book][sym]
        for sym, rows in hist.items():
            if sym in st[book]:
                continue
            f = features(rows, now_ms)
            if carry_matches(f):
                st[book][sym] = {"ts": now_ms, "entry": f["mark"], "hi": f["mark"], "lo": f["mark"],
                                 "last": f["mark"], "fund72": f["fund72"], "ret24": f["ret24"],
                                 "fund_hi30": self._hi30(sym, now_ms)}

    def fund50_results(self):
        try:
            with open(self.dir / "fund50_results.csv", newline="") as f:
                return list(csv.DictReader(f))
        except FileNotFoundError:
            return []

    def fund50_report(self, now_ms=None):
        """/fund: the funding-momentum paper book -- open lots by coin, closed tally net of funding and fees."""
        now_ms = now_ms or time.time() * 1000
        st, rows = self.load_state(), self.fund50_results()
        lots = st["fund50"]
        lines = ["<b>Funding momentum</b> (paper) — long Aster coins with 3d funding ≥ +50%/yr, listed ≥ 60d, "
                 f"≥ $1M/day\n$100 lot per coin per day while it qualifies · hold 7d · stop −40% · no take-profit"]
        unreal = sum(100 * (x["last"] / x["entry"] - 1 - x["funding"]) for x in lots.values())
        lines.append(f"\n<b>Open: {len(lots)} lots</b> · unrealised ${unreal:+,.0f} (after funding)")
        by = {}
        for x in lots.values():
            by.setdefault(x["symbol"], []).append(x)
        for sym, xs in sorted(by.items(), key=lambda kv: -len(kv[1])):
            r = [x["last"] / x["entry"] - 1 for x in xs]
            lines.append(f"• {sym.replace('USDT', '')}: {len(xs)} lot{'s' if len(xs) > 1 else ''}, "
                         f"{statistics.mean(r):+.1%} avg, oldest {(now_ms - min(x['ts'] for x in xs)) / HOUR_MS / 24:.1f}d, "
                         f"3d funding {xs[-1]['fund72']:+.0%}/yr")
        if not rows:
            lines.append("\n<b>Closed: none yet</b> — first exits 7 days after the first lots")
            return "\n".join(lines)
        ret = [float(x["ret"]) for x in rows]
        net = [float(x["ret"]) - float(x["funding"]) - FUND50_COST for x in rows]
        first = min(int(x["signal_ms"]) for x in rows)
        lines += [f"\n<b>Closed: {len(rows)}</b> since {time.strftime('%d %b', time.gmtime(first / 1000))} · "
                  f"win {sum(v > 0 for v in net) / len(net):.0%} · stopped {sum(x['reason'] == 'sl' for x in rows)}",
                  f"per lot (net of funding + 0.2% fees): mean {statistics.mean(net):+.1%}, "
                  f"median {statistics.median(net):+.1%}, best {max(net):+.0%}, worst {min(net):+.0%}",
                  f"P&L <b>${100 * sum(net):+,.0f} net</b> (price ${100 * sum(ret):+,.0f}, "
                  f"funding ${-100 * sum(float(x['funding']) for x in rows):+,.0f})",
                  "<i>backtest per lot: mean +0.9%, median −3.8%, 40% win — judge on the mean after a few hundred lots</i>",
                  "\n<b>Last exits</b>"]
        for x in sorted(rows, key=lambda x: int(x["exit_ms"]))[-6:][::-1]:
            lines.append(f"• {x['symbol'].replace('USDT', '')} {float(x['ret']) - float(x['funding']):+.1%} ({x['reason']}, "
                         f"{time.strftime('%d %b', time.gmtime(int(x['exit_ms']) / 1000))})")
        return "\n".join(lines)

    def _fund50_step(self, st, now_ms, hist, marks):
        lots, last = st["fund50"], st["fund50_last"]
        for lid, x in list(lots.items()):
            sym, px = x["symbol"], marks.get(x["symbol"])
            rows = hist.get(sym) or []
            fund_now = rows[-1]["fund"] if rows and rows[-1]["fund"] is not None else None
            if fund_now is not None:                  # longs pay positive funding, accrued since the last sweep
                x["funding"] += fund_now * (now_ms - x["t_acc"]) / HOUR_MS / 8760
            x["t_acc"] = now_ms
            if px:
                x["hi"], x["lo"], x["last"], x["t_mark"] = max(x["hi"], px), min(x["lo"], px), px, now_ms
            ret, reason = x["last"] / x["entry"] - 1, None
            if ret <= -FUND50_SL:
                ret, reason = -FUND50_SL, "sl"
            elif now_ms - x["ts"] >= FUND50_HOURS * HOUR_MS:
                reason = "time"
            elif now_ms - x["t_mark"] >= FUND50_STALE_HOURS * HOUR_MS:
                reason = "stale"
            if reason:
                _append_csv(self.dir / "fund50_results.csv", FUND50_COLS, {
                    "signal_ms": int(x["ts"]), "symbol": sym, "entry": f"{x['entry']:.6g}", "fund72": f"{x['fund72']:.4g}",
                    "vol": f"{x['vol']:.0f}", "exit_ms": int(now_ms), "ret": f"{ret:.6g}", "funding": f"{x['funding']:.6g}",
                    "reason": reason, "max": f"{x['hi'] / x['entry'] - 1:.6g}", "min": f"{x['lo'] / x['entry'] - 1:.6g}"})
                del lots[lid]
        for sym, rows in hist.items():
            if now_ms - last.get(sym, 0) < FUND50_REBUY_HOURS * HOUR_MS:
                continue
            f = fund50_features(rows, now_ms)
            if fund50_matches(f):
                last[sym] = now_ms
                lots[f"{sym}|{int(now_ms)}"] = {"symbol": sym, "ts": now_ms, "entry": f["mark"], "hi": f["mark"],
                                                "lo": f["mark"], "last": f["mark"], "t_mark": now_ms, "t_acc": now_ms,
                                                "fund72": f["fund72"], "vol": f["vol"], "funding": 0.0}

    def _hi30(self, sym, now_ms):
        """30d peak funding, fetched once per sweep even when both books open the coin."""
        if sym not in self._hi30_cache:
            self._hi30_cache[sym] = self.fund_hi30(sym, now_ms)
        return self._hi30_cache[sym]

    def step(self, now_ms, hist=None):
        """Process the sweep at now_ms: follow-ups for watched coins, then new matches.
        Returns the messages to send."""
        st = self.load_state()
        hist = load_history(now_ms) if hist is None else hist
        marks = {s: rows[-1]["mark"] for s, rows in hist.items()
                 if rows and rows[-1]["mark"] and now_ms - rows[-1]["ts"] <= 2 * HOUR_MS}
        msgs = []
        for sym, w in list(st["active"].items()):
            px = marks.get(sym)
            if px:
                w["hi"], w["lo"], w["last"] = max(w["hi"], px), min(w["lo"], px), px
            age_h = (now_ms - w["ts"]) / HOUR_MS
            if age_h >= 24 and "r24" not in w:
                w.update(r24=w["last"] / w["entry"] - 1, hi24=w["hi"] / w["entry"] - 1, lo24=w["lo"] / w["entry"] - 1)
                msgs.append(f"⏱ wake-watch {sym} after 24h: {w['r24']:+.0%} (max {w['hi24']:+.0%}, "
                            f"min {w['lo24']:+.0%}) from {w['entry']:.6g}")
            if age_h >= 72:
                row = {"signal_ms": int(w["ts"]), "symbol": sym, "entry": w["entry"],
                       "max_24h": w.get("hi24", w["hi"] / w["entry"] - 1),
                       "min_24h": w.get("lo24", w["lo"] / w["entry"] - 1),
                       "ret_24h": w.get("r24", w["last"] / w["entry"] - 1),
                       "max_72h": w["hi"] / w["entry"] - 1, "min_72h": w["lo"] / w["entry"] - 1,
                       "ret_72h": w["last"] / w["entry"] - 1,
                       "flat": int(bool(w.get("flat"))), "liquid": int(bool(w.get("liquid"))),
                       "carry": int(bool(w.get("carry")))}
                _append_csv(self.results_file, RESULT_COLS,
                            {k: (f"{v:.6g}" if isinstance(v, float) else v) for k, v in row.items()})
                del st["active"][sym]
                msgs.append(f"🏁 wake-watch {sym} after 72h: {row['ret_72h']:+.0%} (max {row['max_72h']:+.0%}, "
                            f"min {row['min_72h']:+.0%})\nrunning tally — {self.stats_line()}")
        for sym, rows in hist.items():
            if sym in st["active"] or now_ms - st["last_alert"].get(sym, 0) < REARM_HOURS * HOUR_MS:
                continue
            f = features(rows, now_ms)
            if not matches(f):
                continue
            st["last_alert"][sym] = now_ms
            st["active"][sym] = {"ts": now_ms, "entry": f["mark"], "hi": f["mark"], "lo": f["mark"], "last": f["mark"],
                                 **variants(f)}
            msgs.append(
                f"👀 <b>wake-up watch: {sym}</b> @ {f['mark']:.6g} — looks like AIN before its run\n"
                f"  funding {f['fund']:+.0%}/yr, up {f['d_fund']:+.0%} on its baseline {f['fund_base']:+.0%}\n"
                f"  MEXC offers within 5% at {f['ask_ratio']:.0%} of normal · price {f['px_chg6']:+.0%} over 6h\n"
                f"  +{f['gain30']:.0%} day in the last 30d · listed {f['age']:.0f}d · scam score {f['score']:.0f}\n"
                f"  Aster vol ${f.get('vol') or 0:,.0f}/24h · 3d funding "
                f"{'n/a' if f.get('fund72') is None else format(f['fund72'], '+.0%')}/yr · variants: {tags(st['active'][sym])}\n"
                f"  <i>WATCH ONLY: of the first 4 such cases 1 ran (AIN), 1 rose 21%, 2 went nowhere. "
                f"Reports at 24h and 72h.</i>\n{self.stats_line()}")
        self._hi30_cache = {}
        if PAPER_BOOKS:
            for book in CARRY_BOOKS:
                self._carry_step(st, now_ms, hist, marks, book)
            self._fund50_step(st, now_ms, hist, marks)
        st["last_sweep"] = now_ms
        self.save_state(st)
        return msgs


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--datadir", default="./wakewatch")
    p.add_argument("--once", action="store_true")
    a = p.parse_args()
    w = Watch(a.datadir)
    print(f"wake watch up | logs {LOG_DIR} | state {w.dir}", flush=True)
    while True:
        try:
            t = latest_sweep_ms()
            if t and t > w.load_state()["last_sweep"]:
                for m in w.step(t):
                    print(m.replace("\n", " | "), flush=True)
                    if not (w.dir / "muted").exists():   # touch <datadir>/muted to silence Telegram (signals still logged)
                        tg.send(m)
        except Exception as e:                       # never die on a bad log line
            print(f"step failed: {e}", flush=True)
        if a.once:
            break
        time.sleep(60)


if __name__ == "__main__":
    main()
