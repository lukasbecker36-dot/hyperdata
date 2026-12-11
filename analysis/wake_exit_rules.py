#!/usr/bin/env python3
"""Wake-live exit rules: replay every liquid wake signal on Aster 5m bars + funding and compare exits.

Base rule = wake_live.py today: long $100 at 2x isolated (liquidation ~-47%), half at +30%, rest at +100%,
stop at entry on the rest once the +30% half fills, out at 24h if it never traded +10% (and no +30% half),
out at 72h. Candidate extra exits, all only BEFORE the +30% half (after it the entry stop already protects):
  stop-X     sell if price falls X% below entry
  trail-Y    sell if price falls Y% below the highest price since entry
  fund-Z     sell at the bar close after Aster funding settles at or below Z (per-interval rate)
Fills: stops/trails/liquidation fill at the trigger or the bar's open if it gapped through it; a bar that
touches both a stop and a take-profit is taken as the stop (conservative). Fees 4bp/side; funding paid on
the remaining position at each settlement.

  python analysis/wake_exit_rules.py --signals wake_watch_results.csv --live wake_live_trades.csv --cache DIR
"""
import argparse
import csv
import json
import os
import time

import requests

ASTER = "https://fapi.asterdex.com"
H = 3_600_000
BAR = 5 * 60_000
FEE = 0.0004
LIQ = -0.47
TP1, TP2, NOPROG_H, NOPROG_PEAK, HOLD_H = 0.30, 1.00, 24, 0.10, 72


def get(path, **params):
    for k in range(5):
        r = requests.get(ASTER + path, params=params, timeout=20)
        if r.status_code == 200:
            return r.json()
        time.sleep(2 * (k + 1))
    r.raise_for_status()


def load(sym, sig_ms, cache):
    fn = os.path.join(cache, f"{sym}_{sig_ms}.json")
    if os.path.exists(fn):
        d = json.load(open(fn))
        if d.get("complete"):
            return d
    end = sig_ms + (HOLD_H + 1) * H
    bars = []
    t = sig_ms - BAR
    while t < min(end, int(time.time() * 1000)):
        got = get("/fapi/v1/klines", symbol=sym, interval="5m", startTime=t, endTime=end, limit=1500)
        if not got:
            break
        bars += [[int(b[0]), float(b[1]), float(b[2]), float(b[3]), float(b[4])] for b in got]
        t = int(got[-1][0]) + BAR
        if len(got) < 1500:
            break
    fund = get("/fapi/v1/fundingRate", symbol=sym, startTime=sig_ms - 24 * H, endTime=end, limit=1000) or []
    fund = [[int(f["fundingTime"]), float(f["fundingRate"])] for f in fund]
    d = {"bars": bars, "fund": fund, "complete": int(time.time() * 1000) > end + H}
    json.dump(d, open(fn, "w"))
    return d


def sim(d, sig_ms, stop=None, trail=None, fund_z=None):
    bars = [b for b in d["bars"] if b[0] >= sig_ms - BAR + 1]
    if not bars:
        return None
    E = bars[0][1]
    rem, pnl, fees, funding = 1.0, 0.0, FEE, 0.0       # pnl/fees/funding as fractions of $100 notional
    tp1 = False
    peak = E
    fund = [f for f in d["fund"] if f[0] > bars[0][0]]
    fi = 0
    reason = "open"
    exit_t = None

    def sell(frac, px):
        nonlocal rem, pnl, fees
        pnl += frac * (px / E - 1)
        fees += frac * FEE * px / E
        rem = round(rem - frac, 9)

    for b in bars:
        t, o, h, l, c = b
        age = (t + BAR - sig_ms) / H
        while fi < len(fund) and fund[fi][0] <= t + BAR:     # settlements during this bar
            funding -= rem * fund[fi][1] * c / E
            if fund_z is not None and not tp1 and fund[fi][1] <= fund_z and rem > 0:
                sell(rem, c)
                reason, exit_t = "funding reset", t
            fi += 1
        if rem <= 0:
            break
        # downside first (conservative)
        floors = [(E * (1 + LIQ), "liquidated")]
        if tp1:
            floors.append((E, "entry stop"))
        else:
            if stop is not None:
                floors.append((E * (1 - stop), f"stop -{stop:.0%}"))
            if trail is not None:
                floors.append((peak * (1 - trail), f"trail -{trail:.0%}"))
        px, why = max(floors)
        if l <= px:
            sell(rem, min(px, o))
            reason, exit_t = why, t
            break
        if not tp1 and h >= E * (1 + TP1):
            sell(0.5, E * (1 + TP1))
            tp1 = True
        if tp1 and h >= E * (1 + TP2):
            sell(rem, E * (1 + TP2))
            reason, exit_t = "take-profits", t
            break
        peak = max(peak, h)
        if not tp1 and age >= NOPROG_H and age < NOPROG_H + BAR / H and peak < E * (1 + NOPROG_PEAK):
            sell(rem, c)
            reason, exit_t = "no progress", t
            break
        if age >= HOLD_H:
            sell(rem, c)
            reason, exit_t = "72h", t
            break
    if rem > 0 and reason == "open":
        pnl += rem * (bars[-1][4] / E - 1)                 # still open: marked to the last close
    return {"net": 100 * (pnl - fees + funding), "reason": reason, "tp1": tp1, "exit_t": exit_t}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--signals", required=True)
    ap.add_argument("--live", required=True)
    ap.add_argument("--cache", required=True)
    a = ap.parse_args()
    os.makedirs(a.cache, exist_ok=True)
    sigs = {(r["symbol"], int(r["signal_ms"])) for r in csv.DictReader(open(a.signals)) if r["liquid"] == "1"}
    sigs |= {(r["symbol"], int(r["signal_ms"])) for r in csv.DictReader(open(a.live))}
    sigs = sorted(sigs, key=lambda s: s[1])
    data = {}
    for sym, ms in sigs:
        try:
            data[(sym, ms)] = load(sym, ms, a.cache)
        except Exception as e:                               # delisted etc.
            print("skip", sym, ms, e)
    rules = [("base (live today)", {})]
    rules += [(f"stop -{x:.0%}", {"stop": x}) for x in (0.15, 0.20, 0.25, 0.30, 0.35)]
    rules += [(f"trail -{y:.0%} from peak", {"trail": y}) for y in (0.15, 0.20, 0.25, 0.30, 0.35)]
    rules += [(f"funding <= {z * 1e4:g}bp", {"fund_z": z}) for z in (0.0, 0.00005, 0.0001)]
    print(f"{len(data)} signals\n")
    print(f"{'rule':<24}{'net $':>8}{'liqs':>6}{'worst':>8}{'<-20':>6}{'TP1':>5}{'maxDD':>8}{'top3':>7}")
    for name, kw in rules:
        res = [r for r in (sim(d, ms, **kw) for (sym, ms), d in data.items()) if r]
        nets = [r["net"] for r in res]
        cum = peak = dd = 0.0
        for r in sorted(res, key=lambda r: r["exit_t"] or 9e18):
            cum += r["net"]
            peak = max(peak, cum)
            dd = min(dd, cum - peak)
        print(f"{name:<24}{sum(nets):>8.0f}{sum(r['reason'] == 'liquidated' for r in res):>6}{min(nets):>8.1f}"
              f"{sum(n < -20 for n in nets):>6}{sum(r['tp1'] for r in res):>5}{dd:>8.0f}"
              f"{sum(sorted(nets)[-3:]):>7.0f}")


if __name__ == "__main__":
    main()
