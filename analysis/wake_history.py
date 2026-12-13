#!/usr/bin/env python3
"""Wake signal over Aster's whole history, without the MEXC order-book condition.

The live wake filter (wake_watch.py) needs MEXC ask depth within 5%, which only exists in the basis
engine's scam-screen logs (from 24 Oct 2026). Everything else can be rebuilt hourly from Aster:

  funding now > +30%/yr and its last-3.5h mean >= 25 points above its 12-36h-ago median
      (funding estimated from Aster's hourly premium-index klines, calibrated against the logs)
  |price change over 6h| < 10%     a +50% day in the last 30 days     listed >= 60 days
  "liquid": Aster 24h quote volume >= $50k                            re-arm 72h per coin

Coins: every Aster USDT coin perpetual in exchangeInfo, including the SETTLING (delisted) ones,
whose history Aster still serves. Coins delisted before they vanished from exchangeInfo are missing.

  python analysis/wake_history.py fetch --cache DIR            # hourly klines, premium, funding per coin
  python analysis/wake_history.py calibrate --cache DIR --logs /opt/basis-trade/output
  python analysis/wake_history.py compare --cache DIR --logs ... --signals5m DIR   # step 1
  python analysis/wake_history.py history --cache DIR --signals5m DIR             # step 2
"""
import argparse
import csv
import gzip
import json
import os
import statistics
import sys
import time
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import wake_exit_rules as W                                      # noqa: E402

H = 3_600_000
DAY = 24 * H
FUND_MIN, FUND_RISE, MAX_MOVE, PRIOR_SPIKE, MIN_AGE_D, REARM_H, LIQUID_VOL = 0.30, 0.25, 0.10, 0.50, 60.0, 72.0, 50_000.0
ASK_RATIO = 0.70
CLAMP, INTEREST = 0.0005, 0.0001          # Binance-style funding: P + clamp(I - P, +-0.05%), I = 0.01% per 8h


# ---------------------------------------------------------------- data
def universe():
    info = W.get("/fapi/v1/exchangeInfo")
    return {s["symbol"]: {"onboard": int(s.get("onboardDate") or 0), "status": s["status"]}
            for s in info["symbols"]
            if s.get("contractType") == "PERPETUAL" and s.get("underlyingType", "COIN") == "COIN"
            and s.get("symbolType", 0) == 0 and s["symbol"].endswith("USDT")
            and s["status"] in ("TRADING", "SETTLING")}


def _page(path, sym, start, step_ms, **kw):
    out, t, now = [], start, int(time.time() * 1000)
    while t < now:
        got = W.get(path, symbol=sym, startTime=t, limit=1500, **kw)
        if not got:
            break
        out += got
        t = int(got[-1][0]) + step_ms
        if len(got) < 1500:
            break
    return out


def fetch(cache):
    os.makedirs(cache, exist_ok=True)
    uni = universe()
    json.dump(uni, open(os.path.join(cache, "_universe.json"), "w"))
    for i, (sym, u) in enumerate(sorted(uni.items())):
        fn = os.path.join(cache, f"{sym}.json")
        if os.path.exists(fn):
            continue
        start = max(u["onboard"], 1640995200000) - DAY            # from 2022 at most
        try:
            k = _page("/fapi/v1/klines", sym, start, H, interval="1h")
            p = _page("/fapi/v1/premiumIndexKlines", sym, start, H, interval="1h")
            f, t = [], start
            while True:
                got = W.get("/fapi/v1/fundingRate", symbol=sym, startTime=t, limit=1000) or []
                f += got
                if len(got) < 1000:
                    break
                t = int(got[-1]["fundingTime"]) + 1
        except Exception as e:
            print("skip", sym, e, flush=True)
            continue
        json.dump({"k": [[int(b[0]), float(b[1]), float(b[2]), float(b[3]), float(b[4]), float(b[7])] for b in k],
                   "p": [[int(b[0]), float(b[1]), float(b[2]), float(b[3]), float(b[4])] for b in p],
                   "f": [[int(x["fundingTime"]), float(x["fundingRate"])] for x in f]}, open(fn, "w"))
        print(i, sym, u["status"], len(k), len(p), len(f), flush=True)


def load_coin(cache, sym):
    fn = os.path.join(cache, f"{sym}.json")
    return json.load(open(fn)) if os.path.exists(fn) else None


# ---------------------------------------------------------------- hourly features
def interval_hours(f, t):
    """Funding interval (h) in force at t, from the spacing of settled prints around it."""
    prev = [x for x in f if x[0] <= t][-2:]
    if len(prev) == 2:
        return min(8, max(1, round((prev[1][0] - prev[0][0]) / H)))
    return 8


def hourly(coin, onboard, est="prem2"):
    """Per closed hourly bar: dict(ts=close time, close, fund (annualised, estimated), vol24, gain30, age)."""
    k = coin["k"]
    if len(k) < 24 * 40:
        return []
    prem = {b[0]: b for b in coin["p"]}
    f = coin["f"]
    fi, out = 0, []
    # daily bars for gain30: high over the prior day's close, skipping the first 2 days after listing
    days = {}
    for b in k:
        d = b[0] // DAY
        x = days.setdefault(d, [b[1], b[2], b[3], b[4]])
        x[1], x[2], x[3] = max(x[1], b[2]), min(x[2], b[3]), b[4]
    dkeys = sorted(days)
    vol = [b[5] for b in k]
    csum = [0.0]
    for v in vol:
        csum.append(csum[-1] + v)
    ivl = 8
    window = []                                     # premium closes in the current funding interval
    last_settle = None
    cur_d = j = None
    for i, b in enumerate(k):
        t_close = b[0] + H
        while fi < len(f) and f[fi][0] <= t_close:
            if last_settle is not None:
                ivl = min(8, max(1, round((f[fi][0] - last_settle) / H)))
            last_settle = f[fi][0]
            fi += 1
            window = []
        pb = prem.get(b[0])
        if pb is not None:
            nz = [v for v in (pb[1], pb[4]) if v != 0.0]         # zeros are missing samples, not a 0 premium
            window.append(pb[4] if est != "prem2" else (statistics.mean(nz) if nz else None))
            if window[-1] is None:
                window.pop()
        if est in ("prem", "prem_raw", "prem2") and window:
            P = statistics.mean(window)                              # mean premium so far this interval
            sc = ivl / 8 if est == "prem" else 1.0                   # scaled to the interval, or not
            rate = P * sc + max(-CLAMP * sc, min(CLAMP * sc, INTEREST * sc - P * sc))
            fund = rate * (24 / ivl) * 365
        elif est in ("last", "prem2") and fi > 0:
            fund = f[fi - 1][1] * (24 / ivl) * 365
        else:
            fund = None
        d = b[0] // DAY
        if d != cur_d:
            cur_d, j = d, dkeys.index(d)
        lo = max(0, j - 30)
        gain = 0.0
        for a, c in zip(dkeys[lo:j], dkeys[lo + 1:j + 1]):
            if a * DAY < onboard + 2 * DAY:
                continue
            pc = days[a][3]
            hi = days[c][1] if c != d else max(x[2] for x in k[max(0, i - 23):i + 1] if x[0] // DAY == d)
            if pc > 0:
                gain = max(gain, hi / pc - 1)
        rk = k[max(0, i - 23):i + 1]
        out.append({"ts": t_close, "close": b[4], "rng": sum(x[2] / x[3] - 1 for x in rk if x[3] > 0) / len(rk), "fund": fund, "vol24": csum[i + 1] - csum[max(0, i - 23)],
                    "gain30": gain, "age": (t_close - onboard) / DAY})
    return out


def signals_from_rows(sym, rows, need_ask=False):
    """Apply the wake filter to hourly rows (dicts with ts, close, fund, vol24, gain30, age[, ask5])."""
    out, last = [], -1e18
    idx = {r["ts"]: n for n, r in enumerate(rows)}
    for n, r in enumerate(rows):
        t = r["ts"]
        if t - last < REARM_H * H or r["fund"] is None:
            continue
        lo = n
        while lo > 0 and rows[lo - 1]["ts"] >= t - 36 * H:
            lo -= 1
        win = rows[lo:n + 1]
        recent = [x["fund"] for x in win if x["fund"] is not None and x["ts"] >= t - 3.5 * H]
        base = [x["fund"] for x in win if x["fund"] is not None and t - 36 * H <= x["ts"] <= t - 12 * H]
        then = [x for x in win if abs(x["ts"] - (t - 6 * H)) <= 0.6 * H and x["close"]]
        if len(base) < 12 or not recent or not then:
            continue
        if not (r["fund"] > FUND_MIN and statistics.mean(recent) - statistics.median(base) >= FUND_RISE
                and abs(r["close"] / then[0]["close"] - 1) < MAX_MOVE
                and r["gain30"] is not None and r["gain30"] >= PRIOR_SPIKE
                and r["age"] is not None and r["age"] >= MIN_AGE_D):
            continue
        if need_ask:
            asks = [x["ask5"] for x in win if x.get("ask5") is not None and t - 28 * H <= x["ts"] <= t - 4 * H]
            if len(asks) < 12 or r.get("ask5") is None or statistics.median(asks) <= 0 \
                    or r["ask5"] / statistics.median(asks) > ASK_RATIO:
                continue
        last = t
        out.append({"sym": sym, "ms": int(t), "liquid": (r.get("vol24") or 0) >= LIQUID_VOL, "rng": r.get("rng")})
    return out


# ---------------------------------------------------------------- scam logs (24 Oct onward)
def log_rows(logs):
    hist = {}
    for p in sorted(Path(logs).glob("scam_log_*.csv*")):
        op = gzip.open if p.suffix == ".gz" else open
        with op(p, "rt", newline="", encoding="utf-8", errors="replace") as f:
            for r in csv.DictReader(f):
                try:
                    hist.setdefault(r["symbol"], []).append({
                        "ts": float(r["ts_ms"]), "close": float(r["mark"] or 0) or None,
                        "fund": float(r["funding_apr"]) if r["funding_apr"] else None,
                        "ask5": float(r["mexc_ask_5pct"]) if r["mexc_ask_5pct"] else None,
                        "gain30": float(r["max_day_gain_30d"]) if r["max_day_gain_30d"] else None,
                        "age": float(r["age_days"]) if r["age_days"] else None,
                        "vol24": float(r["perp_volume_usd"]) if r["perp_volume_usd"] else None})
                except (ValueError, KeyError):
                    continue
    for v in hist.values():
        v.sort(key=lambda x: x["ts"])
    return hist


# ---------------------------------------------------------------- replay + stats
def replay(sigs, cache5m, **rule):
    res = []
    for s in sigs:
        try:
            d = W.load(s["sym"], s["ms"], cache5m)
        except Exception:
            continue
        r = W.sim(d, s["ms"], **rule)
        if r:
            res.append({**s, **r})
    return res


def stats(res, label):
    if not res:
        return f"{label:<44} n=0"
    nets = [r["net"] for r in res]
    cum = peak = dd = 0.0
    for r in sorted(res, key=lambda r: r["exit_t"] or 9e18):
        cum += r["net"]
        peak = max(peak, cum)
        dd = min(dd, cum - peak)
    return (f"{label:<44} n={len(nets):<5} net=${sum(nets):>7.0f} mean={statistics.mean(nets):>6.2f} "
            f"median={statistics.median(nets):>6.2f} win={100 * sum(n > 0 for n in nets) / len(nets):>3.0f}% "
            f"maxDD=${dd:>6.0f} worst={min(nets):>6.1f}")


LIVE_RULE = {"stop": 0.30, "trail": 0.35}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", choices=["fetch", "calibrate", "compare", "history"])
    ap.add_argument("--cache", required=True)
    ap.add_argument("--logs", default="/opt/basis-trade/output")
    ap.add_argument("--signals5m", default=None)
    ap.add_argument("--out", default=None)
    ap.add_argument("--est", default="last", help="funding estimate: last (best match to the logs), prem, prem2")
    a = ap.parse_args()
    if a.cmd == "fetch":
        return fetch(a.cache)
    uni = json.load(open(os.path.join(a.cache, "_universe.json")))
    if a.cmd == "calibrate":
        logs = log_rows(a.logs)
        for est in ("prem", "prem2", "last"):
            pairs = []
            for sym, lr in logs.items():
                if sym not in uni:
                    continue
                c = load_coin(a.cache, sym)
                if not c:
                    continue
                hr = {r["ts"] // H: r["fund"] for r in hourly(c, uni[sym]["onboard"], est)}
                for x in lr:
                    e = hr.get(x["ts"] // H)
                    if e is not None and x["fund"] is not None:
                        pairs.append((x["fund"], e))
            xs, ys = zip(*pairs)
            agree = sum((x > FUND_MIN) == (y > FUND_MIN) for x, y in pairs) / len(pairs)
            hi = [(x, y) for x, y in pairs if x > FUND_MIN]
            print(f"{est}: n={len(pairs)} corr={statistics.correlation(xs, ys):.3f} "
                  f"median |err|={statistics.median(abs(x - y) for x, y in pairs):.3f} "
                  f"agree on >30%: {agree:.1%}; of logged >30%: est >30% {sum(y > FUND_MIN for _, y in hi) / max(1, len(hi)):.1%}")
        return
    if a.cmd == "compare":
        logs = log_rows(a.logs)
        t0 = min(r["ts"] for v in logs.values() for r in v) + 40 * H
        t1 = max(r["ts"] for v in logs.values() for r in v) - 73 * H
        ests = ("prem", "prem2", "last")
        groups = {"A live filter (logs, with MEXC)": [], "B logs, no MEXC, has MEXC spot": [],
                  "C logs, no MEXC at all": [], **{f"D rebuilt, funding est {e}": [] for e in ests}}
        for sym, lr in logs.items():
            has_spot = any(x["ask5"] is not None for x in lr)
            groups["A live filter (logs, with MEXC)"] += signals_from_rows(sym, lr, need_ask=True)
            nm = signals_from_rows(sym, lr)
            groups["C logs, no MEXC at all"] += nm
            if has_spot:
                groups["B logs, no MEXC, has MEXC spot"] += nm
        for sym, u in uni.items():
            c = load_coin(a.cache, sym)
            if c:
                for e in ests:
                    groups[f"D rebuilt, funding est {e}"] += signals_from_rows(sym, hourly(c, u["onboard"], e))
        for g in groups:
            groups[g] = [x for x in groups[g] if t0 <= x["ms"] <= t1 and x["liquid"]]
            print(stats(replay(groups[g], a.signals5m, **LIVE_RULE), g), flush=True)

        def near(x, ys):                                             # same coin, signal within 12h
            return any(y["sym"] == x["sym"] and abs(y["ms"] - x["ms"]) <= 12 * H for y in ys)
        for ref in ("A live filter (logs, with MEXC)", "C logs, no MEXC at all"):
            for e in ests:
                d = groups[f"D rebuilt, funding est {e}"]
                hit = sum(near(x, d) for x in groups[ref])
                extra = sum(not near(x, groups[ref]) for x in d)
                print(f"est {e}: finds {hit}/{len(groups[ref])} of '{ref}', {extra}/{len(d)} of its own are not in it")
        return
    if a.cmd == "history":
        sigs = []
        for sym, u in uni.items():
            c = load_coin(a.cache, sym)
            if c:
                sigs += [dict(s, status=u["status"]) for s in signals_from_rows(sym, hourly(c, u["onboard"], a.est))]
        sigs = [s for s in sigs if s["liquid"] and s["ms"] < time.time() * 1000 - 73 * H]
        sigs.sort(key=lambda s: s["ms"])
        print(len(sigs), "liquid signals", flush=True)
        base = replay(sigs, a.signals5m)
        live = replay(sigs, a.signals5m, **LIVE_RULE)
        if a.out:
            json.dump(live, open(a.out, "w"))
        print(stats(base, "old rule (2x liquidation as the stop)"))
        print(stats(live, "live rule (-30% stop, trail 35%)"))
        print(stats([r for r in live if r["status"] == "SETTLING"], "  of which delisted coins"))
        by_q = {}
        for r in live:
            q = time.strftime("%Y-Q", time.gmtime(r["ms"] / 1000)) + str((time.gmtime(r["ms"] / 1000).tm_mon - 1) // 3 + 1)
            by_q.setdefault(q, []).append(r)
        for q in sorted(by_q):
            print(stats(by_q[q], "  " + q))
        # volatility size tiers (0.5/1/1.5x by the 24h hourly range), terciles from earlier signals only
        hist, mult = [], []
        for r in live:
            h = sorted(hist)
            mult.append(1.0 if r["rng"] is None or len(h) < 30 else
                        0.5 if r["rng"] < h[len(h) // 3] else 1.0 if r["rng"] < h[2 * len(h) // 3] else 1.5)
            if r["rng"] is not None:
                hist.append(r["rng"])
        print(stats([dict(r, net=r["net"] * m) for r, m in zip(live, mult)], "live rule, 0.5/1/1.5x sizing (walk-fwd)"))
        for t in (0.5, 1.0, 1.5):
            print(stats([r for r, m in zip(live, mult) if m == t], f"  tier {t}x, at $100"))
        for x in (0.20, 0.25, 0.35):
            print(stats(replay(sigs, a.signals5m, stop=x, trail=0.35), f"stop -{x:.0%}, trail 35%"))
        for y in (0.25, 0.30, 0.45):
            print(stats(replay(sigs, a.signals5m, stop=0.30, trail=y), f"stop -30%, trail {y:.0%}"))


if __name__ == "__main__":
    main()
