#!/usr/bin/env python3
"""
Hyperliquid volume-breakout FADE — autonomous PAPER-TRADING bot.

Strategy (see README / backtest_report.html):
  ENTRY gates, evaluated on each closed bar, per perp:
    1. volume spike : bar volume >= 5x trailing-24h median
    2. breakout     : close pierces the prior-24h high (up) or low (down)
    3. high vol     : trailing-24h realized vol >= calibrated 60th-pct threshold
    4. crowd-aligned: breakout direction matches funding sign (up-brk & +funding, or down-brk & -funding)
    5. liquidity    : HIGH or MID tier (by 24h notional volume)
  Fade the breakout (short an up-breakout / long a down-breakout), one position per coin.
  EXIT: price closes back INSIDE the prior-24h range (reclaim), OR 8h time backstop. No price stop.

Execution (paper): assume MAKER fill at the current best price on our side of the book
  - short entry -> sell at best ASK ; short exit -> buy at best BID
  - long  entry -> buy  at best BID ; long  exit -> sell at best ASK
P&L logged inclusive of maker fees (both sides).

Run TWO instances to compare timeframes live:
  python paper_bot.py --interval 5m
  python paper_bot.py --interval 15m
"""
import argparse, bisect, json, os, sys, time, math, csv
from datetime import datetime, timezone
import urllib.request
try:
    import telegram_notify as tg          # optional Telegram push; must never break trading
except Exception:
    tg = None

API = "https://api.hyperliquid.xyz/info"

# ---- strategy constants (match the backtest) ----
VOL_MULT      = 5.0          # volume-spike multiple
WIN_HOURS     = 24           # lookback for range / vol-median / realized-vol
BACKSTOP_HRS  = 8            # max hold
RV_PCTILE     = 0.60         # keep top 40% realized vol -> threshold = 60th pct of signal rv
MAKER_FEE     = 0.00015      # 1.5 bps per side (Hyperliquid base maker fee)
NOTIONAL      = 100.0        # USD notional per paper trade
LEVERAGE      = 3.0          # isolated-margin leverage; margin posted = NOTIONAL/LEVERAGE. 0 = off
MAINT_MARGIN  = 0.05         # maintenance-margin fraction (approx; Hyperliquid is per-asset)
MAX_POSITIONS = 40           # concurrency cap (risk control; no price stop)
CALIB_DAYS    = 15           # history pulled at startup to calibrate rv threshold
# entry trigger: "breakout" (24h range pierce) or "bollinger" (price z-score vs a moving mean).
# Bollinger validated OOS in Phase 3 (|z|>=2.5 beat the range-breakout). See IMPROVEMENT_PLAN.md.
BOLL_HOURS    = 20           # Bollinger MA/std lookback in hours (~matches the validated 20-bar 1h window)
BOLL_K        = 2.5          # z-score band for entry: fade |z| >= BOLL_K
# avg-trade-size sizing (whale-vs-crowd): scale notional by the spike's avg-trade-size ratio
# (v/n vs trailing median). Big-trade spikes fade harder -> bet more. Opt-in via --size-by-ats.
SIZE_REF      = 2.0          # ats-ratio mapping to 1.0x notional (a typical spike)
SIZE_MIN      = 0.5          # notional multiplier floor
SIZE_MAX      = 3.0          # notional multiplier cap
PIERCE_REF    = 0.5          # pierce percentile that maps to a 1.0x tilt (the median)
PIERCE_MAX    = 2.0          # cap on the pierce leg alone
MULT_MAX      = 4.0          # cap on ats x pierce. Unclipped the product spans 0.25-6.0x.
                             # Stated as a MULTIPLIER, not in dollars: the binding
                             # quantity is the worst-case margin of ONE isolated
                             # position, MULT_MAX x notional / leverage. _lev_for can
                             # floor leverage at 1x, so the worst case is the whole
                             # MULT_MAX x notional sitting as margin in a single
                             # position -- all of which an isolated liquidation loses.
                             # Not a tail bound: replaying 917 live trades
                             # (analysis/mult_margin.py) 2.5% hit 4.0x, 9.4% run at 1x
                             # and 3 were BOTH, so the observed worst equals the
                             # theoretical worst. The invariant to hold when resizing:
                             #     MULT_MAX x notional / collateral  ~=  25%
                             # (24.8% at $24/$387, 24.7% at $44/$713). SIZE_MIN x
                             # notional must also clear MIN_NOTIONAL. Raising the
                             # notional WITHOUT the collateral is what breaks this.
# fallback rv thresholds if calibration fails (computed 2026-07 from historical data)
RV_FALLBACK   = {"5m": 0.00256, "15m": 0.00514}

INTERVAL_MIN  = {"5m": 5, "15m": 15}
POLL_OFFSET_S = 15           # seconds after bar close to poll (let candle settle)

# Shared candle cache. Six bots on this host (paper arms + the live ATS bot) wake at the same
# bar close and ask HL for the same 15m candles of the same coins -- ~600 identical requests per
# bar that rate-limit the shared IP. The first bot to need a coin after a bar close fetches it and
# writes it here; the others read it. A cached copy is only served if it was fetched at least
# CANDLE_SETTLE_MS after the latest bar close (so the closed bars are final) and reaches back to
# the requested start; it is sliced to that start, so callers see what HL would have returned.
CANDLE_CACHE_DIR = os.environ.get("CANDLE_CACHE_DIR",
                                  os.path.join(os.path.dirname(os.path.abspath(__file__)), "candle_cache"))
CANDLE_SETTLE_MS = POLL_OFFSET_S * 1000
try:
    import fcntl                         # per-coin lock: concurrent bots wait for one fetch
except ImportError:                      # (Windows dev box: no lock, cache still works)
    fcntl = None


def cached_candles(coin, interval, bar_ms, start, end, fetch, now=None):
    """Candles for coin/interval from `start`, via the shared cache. `fetch(start, end)` hits HL."""
    now = now_ms() if now is None else now
    last_close = (now // bar_ms) * bar_ms
    d = os.path.join(CANDLE_CACHE_DIR, interval)
    os.makedirs(d, exist_ok=True)
    safe = "".join(ch if ch.isalnum() else "_" for ch in coin)
    path = os.path.join(d, safe + ".json")
    lock = open(path + ".lock", "a")
    try:
        if fcntl:
            fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            with open(path) as f:
                c = json.load(f)
            if c["fetched_ms"] >= last_close + CANDLE_SETTLE_MS and c["start"] <= start:
                return [x for x in c["candles"] if x["T"] >= start]    # bars from the one holding start
        except (OSError, ValueError, KeyError, TypeError):
            pass
        got = fetch(start, end) or []
        fetched = now_ms()
        if fetched >= last_close + CANDLE_SETTLE_MS:      # too soon after the close: don't share it
            tmp = f"{path}.{os.getpid()}.tmp"
            with open(tmp, "w") as f:
                json.dump({"fetched_ms": fetched, "start": start, "candles": got}, f)
            os.replace(tmp, path)
        return got
    finally:
        if fcntl:
            fcntl.flock(lock, fcntl.LOCK_UN)
        lock.close()


def hl_post(body, tries=8):
    """POST to /info, retrying. HTTP 429 gets exponential backoff (capped 30s).

    Every arm on this host wakes at bar close and fires ~180 candle requests, so the
    shared IP does get rate-limited (observed 1-6 times/day). The old flat 1s-per-retry
    backoff was far too short to outlast a limiter window, so a 429 killed the whole
    cycle -- losing that bar's entry signals AND its exit checks. Waiting it out costs
    seconds; losing a cycle costs a trade.
    """
    data = json.dumps(body).encode()
    last = None
    for a in range(tries):
        try:
            req = urllib.request.Request(API, data=data, headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.load(r)
        except Exception as e:
            last = e
            code = getattr(e, "code", None)
            time.sleep(min(30.0, 2.0 ** a) if code == 429 else 1.0 * (a + 1))
    raise last


def now_ms():
    return int(time.time() * 1000)


def iso(ms):
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


class Bot:
    def __init__(self, interval, datadir, tiers=("HIGH", "MID"), trigger="breakout", size_by_ats=False):
        self.interval = interval
        self.tiers = tuple(tiers)            # liquidity tiers to trade (Phase 2: MID-only wins)
        self.trigger = trigger               # "breakout" or "bollinger" (Phase 3)
        self.size_by_ats = size_by_ats       # scale notional by avg-trade-size ratio (whale-vs-crowd)
        self.bar_min = INTERVAL_MIN[interval]
        self.boll_n = max(5, int(BOLL_HOURS * 60 / INTERVAL_MIN[interval]))  # Bollinger lookback in bars
        self.bar_ms = self.bar_min * 60 * 1000
        self.win = int(WIN_HOURS * 60 / self.bar_min)          # bars in 24h
        self.backstop_ms = BACKSTOP_HRS * 3600 * 1000
        self.datadir = datadir
        os.makedirs(datadir, exist_ok=True)
        self.trade_csv = os.path.join(datadir, f"trades_{interval}.csv")
        self.state_file = os.path.join(datadir, f"state_{interval}.json")
        self.log_file = os.path.join(datadir, f"bot_{interval}.log")
        self.positions = {}     # symbol -> dict(dir, entry_px, entry_ms, prior_high, prior_low)
        self.cum_pnl = 0.0
        self.n_closed = 0
        self.n_win = 0
        self.n_liq = 0
        # arm label for Telegram (paper_15m_mid -> "15m-mid"), so each arm is distinguishable
        base = os.path.basename(os.path.normpath(datadir))
        self.label = (base[6:] if base.startswith("paper_") else base).replace("_", "-") or interval
        self._last_summary_day = None
        self.universe = {}      # symbol -> tier
        self.rv_thr = RV_FALLBACK[interval]
        # percentile of recent signal rv used as the gate. Per-instance so an arm can
        # move it without touching the others; defaults to the module constant, so the
        # paper arms are unchanged.
        self.rv_pctile = RV_PCTILE
        # pierce-depth sizing (analysis/pierce_deploy.py). Off unless an arm turns it on.
        self.size_by_pierce = False
        self.pierce_dist = []
        # what the gate WOULD be at the reference 60th percentile. Only differs from
        # rv_thr when rv_pctile has been moved, and it is what makes the added trades
        # separable afterwards: rv < rv_thr_ref means the old gate would have skipped it.
        self.rv_thr_ref = self.rv_thr
        # isolated-margin liquidation distance: the adverse move (fraction of notional)
        # that wipes posted margin down to maintenance -> forced exit. None disables it.
        lm = (1.0 / LEVERAGE - MAINT_MARGIN) if LEVERAGE and LEVERAGE > 0 else None
        self.liq_move = lm if (lm is not None and lm > 0) else None
        self._load_state()
        if not os.path.exists(self.trade_csv):
            with open(self.trade_csv, "w", newline="") as f:
                csv.writer(f).writerow([
                    "close_time","symbol","side","entry_time","entry_px","exit_px","hold_h",
                    "gross_bps","fee_bps","net_bps","pnl_usd","reason",
                    "entry_bid","entry_ask","exit_bid","exit_ask","cum_pnl"])

    # ---------- logging / state ----------
    def log(self, msg):
        line = f"{iso(now_ms())}  {msg}"
        print(line, flush=True)
        with open(self.log_file, "a") as f:
            f.write(line + "\n")

    def notify(self, msg):
        """Best-effort Telegram push, tagged with this arm's label. Never raises."""
        if tg is None or not tg.enabled():
            return
        try:
            tg.send(f"<b>[{self.label}]</b> {msg}")
        except Exception:
            pass

    def _winrate(self):
        return self.n_win / self.n_closed * 100 if self.n_closed else 0.0

    # Off at the user's request (2026-10-26): /status gives the same numbers on demand.
    # Applies to every arm, live included (LiveBot inherits this).
    DAILY_SUMMARY = False

    def _maybe_daily_summary(self):
        """Once per UTC day, push a P&L snapshot (skips the first cycle after (re)start)."""
        today = datetime.now(timezone.utc).date()
        if self._last_summary_day == today:
            return
        if self._last_summary_day is not None and self.DAILY_SUMMARY:
            self.notify(f"\U0001F4C8 daily summary\ncum P&amp;L: ${self.cum_pnl:+.2f}\n"
                        f"closed: {self.n_closed}  win: {self._winrate():.0f}%  liq: {self.n_liq}\n"
                        f"open: {len(self.positions)}")
        self._last_summary_day = today

    def _save_state(self):
        with open(self.state_file, "w") as f:
            json.dump({"positions": self.positions, "cum_pnl": self.cum_pnl,
                       "n_closed": self.n_closed, "n_win": self.n_win, "n_liq": self.n_liq}, f)

    def _load_state(self):
        if os.path.exists(self.state_file):
            try:
                s = json.load(open(self.state_file))
                self.positions = s.get("positions", {})
                self.cum_pnl = s.get("cum_pnl", 0.0)
                self.n_closed = s.get("n_closed", 0)
                self.n_win = s.get("n_win", 0)
                self.n_liq = s.get("n_liq", 0)
            except Exception:
                pass

    # ---------- market data ----------
    def load_universe(self):
        m = hl_post({"type": "metaAndAssetCtxs"})
        uni, ctxs = m[0]["universe"], m[1]
        vols = []
        active = []
        for u, c in zip(uni, ctxs):
            if c.get("midPx") is None:      # delisted
                continue
            v = float(c["dayNtlVlm"])
            active.append((u["name"], v))
            vols.append(v)
        vols.sort()
        q1 = vols[len(vols)//3]; q2 = vols[2*len(vols)//3]
        tier = lambda v: "LOW" if v < q1 else ("MID" if v < q2 else "HIGH")
        self.universe = {n: tier(v) for n, v in active}
        self.log(f"universe: {len(self.universe)} active perps  (tier bounds ${q1:,.0f} / ${q2:,.0f})")

    def funding_signs(self):
        m = hl_post({"type": "metaAndAssetCtxs"})
        uni, ctxs = m[0]["universe"], m[1]
        out = {}
        for u, c in zip(uni, ctxs):
            fr = c.get("funding")
            out[u["name"]] = 0 if fr is None else (1 if float(fr) > 0 else (-1 if float(fr) < 0 else 0))
        return out

    def candles(self, coin, lookback_bars):
        start = now_ms() - int(lookback_bars * self.bar_ms)

        def fetch(s, e):
            return hl_post({"type": "candleSnapshot",
                            "req": {"coin": coin, "interval": self.interval, "startTime": s, "endTime": e}})
        return cached_candles(coin, self.interval, self.bar_ms, start, now_ms(), fetch)

    def best_bid_ask(self, coin):
        b = hl_post({"type": "l2Book", "coin": coin})
        lv = b.get("levels")
        if not lv or len(lv) < 2 or not lv[0] or not lv[1]:
            return None
        return float(lv[0][0]["px"]), float(lv[1][0]["px"])   # (bid, ask)

    # ---------- indicators on last closed bar ----------
    def features(self, cs):
        """Return dict for the latest CLOSED bar, or None if insufficient data."""
        closed = [c for c in cs if c["T"] <= now_ms()]
        if len(closed) < self.win + 2:
            return None
        c = [float(x["c"]) for x in closed]
        h = [float(x["h"]) for x in closed]
        l = [float(x["l"]) for x in closed]
        v = [float(x["v"]) for x in closed]
        n = [float(x.get("n", 0)) for x in closed]     # number of trades per bar
        i = len(closed) - 1
        prior_h = max(h[i-self.win:i])
        prior_l = min(l[i-self.win:i])
        pv = sorted(v[i-self.win:i]); med = pv[len(pv)//2]
        vratio = v[i] / med if med > 0 else 0
        # avg-trade-size ratio: (v/n at signal) vs trailing-median(v/n). >1 = unusually big trades.
        ats_ratio = None
        if n[i] > 0:
            pa = sorted(v[j]/n[j] for j in range(i-self.win, i) if n[j] > 0)
            if len(pa) >= self.win // 2 and pa[len(pa)//2] > 0:
                ats_ratio = (v[i]/n[i]) / pa[len(pa)//2]
        rets = [math.log(c[j]/c[j-1]) for j in range(i-self.win+1, i+1)]
        mean = sum(rets)/len(rets)
        rv = (sum((r-mean)**2 for r in rets)/len(rets))**0.5
        # Bollinger price z-score over the last boll_n bars
        seg = c[i-self.boll_n+1:i+1]
        ma = sum(seg)/len(seg)
        sd = (sum((x-ma)**2 for x in seg)/len(seg))**0.5
        z = (c[i]-ma)/sd if sd > 0 else 0.0
        if self.trigger == "bollinger":
            brk = 1 if z >= BOLL_K else (-1 if z <= -BOLL_K else 0)   # overbought=+1 (fade short)
        else:
            brk = 1 if c[i] > prior_h else (-1 if c[i] < prior_l else 0)
        # pierce: how far the close pushed BEYOND the prior 24h range, as a fraction.
        # Signed so it is always >= 0 for a real breakout in either direction, and it is
        # entirely determined by the closed bar, so it is available at decision time.
        pierce = None
        if brk > 0 and prior_h > 0:
            pierce = (c[i] - prior_h) / prior_h
        elif brk < 0 and prior_l > 0:
            pierce = (prior_l - c[i]) / prior_l
        return {"close": c[i], "close_ms": closed[i]["T"], "prior_h": prior_h, "prior_l": prior_l,
                "ma": ma, "z": z, "vratio": vratio, "rv": rv, "brk": brk,
                "ats_ratio": ats_ratio, "pierce": pierce}

    # ---------- strategy predicates ----------
    # These three are the entire strategy surface: what to enter, when to exit, how big.
    # live_bot_ats.py imports them so the real-money arm cannot drift from the paper arm.
    def entry_ok(self, feat, fsign, sym):
        """Entry gates 1-4. Gate 5 (liquidity tier) is applied by the caller."""
        if feat is None:
            return False
        if feat["vratio"] < VOL_MULT or feat["brk"] == 0:
            return False
        if feat["rv"] < self.rv_thr:
            return False
        if feat["brk"] * fsign.get(sym, 0) != 1:       # crowd-aligned
            return False
        return True

    def exit_reason(self, p, feat):
        """'reclaim' (price back inside range / band), 'backstop' (8h), or None."""
        if feat is not None:
            if self.trigger == "bollinger":
                if p["dir"] < 0 and feat["z"] < BOLL_K: return "reclaim"
                if p["dir"] > 0 and feat["z"] > -BOLL_K: return "reclaim"
            else:
                if p["dir"] < 0 and feat["close"] < p["prior_h"]: return "reclaim"
                if p["dir"] > 0 and feat["close"] > p["prior_l"]: return "reclaim"
        if now_ms() - p["entry_ms"] >= self.backstop_ms:
            return "backstop"
        return None

    def size_mult(self, feat):
        """Notional multiplier: avg-trade-size tilt, optionally times a pierce-depth tilt.

        ats: big-trade ("whale") spikes fade harder -> bet more.

        pierce: how far the breakout closed beyond the prior 24h range. The deepest
        third earns +86.5bps at 15m against a +45.6 baseline (t=+5.30), positive in every
        month, stable across halves, and it sorts INSIDE every rv bucket rather than
        proxying the rv gate (analysis/pierce_transfer.py). Applied as a tilt rather than
        a filter: the 1h study found the shallow terciles break even and so are free to
        drop, but at 15m they earn +28.4 and +21.9bps, and this arm runs at 2.2 of 40
        position slots -- capacity is free, so a smaller book costs P&L for nothing
        (analysis/pierce_deploy.py).

        The pierce leg is a PERCENTILE rank against recent signals, calibrated the same
        way as the rv threshold, so the tilt is scale-free across coins and re-centres
        itself as market conditions move. The product is clipped: unclipped it spans
        0.25-6.0x, whose floor would fall under MIN_NOTIONAL and whose ceiling is a
        larger single bet than the liquidation work assumes.
        """
        m = 1.0
        if self.size_by_ats and feat.get("ats_ratio"):
            m *= min(SIZE_MAX, max(SIZE_MIN, feat["ats_ratio"] / SIZE_REF))
        if self.size_by_pierce and feat.get("pierce") is not None and self.pierce_dist:
            pct = bisect.bisect_left(self.pierce_dist, feat["pierce"]) / len(self.pierce_dist)
            m *= min(PIERCE_MAX, max(SIZE_MIN, pct / PIERCE_REF))
        return min(MULT_MAX, max(SIZE_MIN, m))

    # ---------- calibration ----------
    def calibrate(self):
        self.log(f"calibrating rv threshold from last {CALIB_DAYS}d ...")
        rvs = []
        pierces = []
        lb = int(CALIB_DAYS * 24 * 60 / self.bar_min)
        syms = [s for s, t in self.universe.items() if t in self.tiers]
        for k, s in enumerate(syms):
            try:
                cs = self.candles(s, lb)
                closed = [c for c in cs if c["T"] <= now_ms()]
                if len(closed) < self.win + 5:
                    continue
                c = [float(x["c"]) for x in closed]; h=[float(x["h"]) for x in closed]
                ll=[float(x["l"]) for x in closed]; v=[float(x["v"]) for x in closed]
                for i in range(self.win, len(closed)):
                    pv = sorted(v[i-self.win:i]); med = pv[len(pv)//2]
                    if med<=0 or v[i]/med < VOL_MULT: continue
                    ph=max(h[i-self.win:i]); pl=min(ll[i-self.win:i])
                    if not (c[i]>ph or c[i]<pl): continue
                    rets=[math.log(c[j]/c[j-1]) for j in range(i-self.win+1,i+1)]
                    mean=sum(rets)/len(rets); rv=(sum((r-mean)**2 for r in rets)/len(rets))**0.5
                    rvs.append(rv)
                    # pierce depth of the same historical signals, PAIRED WITH rv so the
                    # distribution can be restricted to signals the bot would actually
                    # trade. Ranking against every breakout instead made the tilt run ~20%
                    # long: pierce correlates with rv, the rv gate keeps the top 60%, so
                    # traded signals sat high in a distribution built from a broader
                    # population (live median pierce_pct 0.72 against a designed 0.50).
                    pc = None
                    if c[i] > ph and ph > 0:
                        pc = (c[i]-ph)/ph
                    elif c[i] < pl and pl > 0:
                        pc = (pl-c[i])/pl
                    if pc is not None:
                        pierces.append((rv, pc))
            except Exception:
                pass
            time.sleep(0.05)
        if len(rvs) > 200:
            rvs.sort()
            self.rv_thr = rvs[int(len(rvs)*self.rv_pctile)]
            self.rv_thr_ref = rvs[int(len(rvs)*RV_PCTILE)]
            extra = ("" if abs(self.rv_pctile - RV_PCTILE) < 1e-9 else
                     f"  [{RV_PCTILE:.0%} reference = {self.rv_thr_ref:.6f}]")
            self.log(f"calibrated rv threshold = {self.rv_thr:.6f} "
                     f"@{self.rv_pctile:.0%}  (from {len(rvs)} signals){extra}")
        else:
            self.log(f"calibration thin ({len(rvs)}), using fallback rv threshold {self.rv_thr:.6f}")
        # restrict to signals that clear the rv gate -- the population actually traded
        gated = [pc for rv, pc in pierces if rv >= self.rv_thr]
        if len(gated) > 200:
            self.pierce_dist = sorted(gated)
            q = self.pierce_dist
            self.log(f"calibrated pierce distribution: {len(q)} signals, "
                     f"median {q[len(q)//2]:.5f}, p90 {q[int(len(q)*0.9)]:.5f} "
                     f"[rv-gated: {len(gated)} of {len(pierces)}]"
                     + ("" if self.size_by_pierce else "  (logged only, sizing off)"))
        elif self.size_by_pierce:
            self.log(f"pierce calibration thin ({len(gated)}) — pierce sizing DISABLED "
                     f"for this cycle rather than run on a guessed distribution")
            self.pierce_dist = []

    # ---------- trade ops ----------
    def open_pos(self, sym, brk, feat):
        ba = self.best_bid_ask(sym)
        if ba is None: return
        bid, ask = ba
        if brk == 1:      # up-breakout -> fade SHORT -> sell at ask (maker)
            d, entry = -1, ask
        else:             # down-breakout -> fade LONG -> buy at bid (maker)
            d, entry = 1, bid
        mult = self.size_mult(feat)
        notional = NOTIONAL * mult
        self.positions[sym] = {"dir": d, "entry_px": entry, "entry_ms": feat["close_ms"],
                               "prior_h": feat["prior_h"], "prior_l": feat["prior_l"],
                               "entry_bid": bid, "entry_ask": ask, "notional": notional}
        sig = f"z={feat['z']:+.2f}" if self.trigger == "bollinger" else "brk"
        szs = f" size={mult:.1f}x" if self.size_by_ats else ""
        self.log(f"OPEN  {sym:12s} {'SHORT' if d<0 else 'LONG ':5s} @ {entry:.6g}  "
                 f"({sig} vr={feat['vratio']:.1f}x rv={feat['rv']:.4f}{szs})  open={len(self.positions)}")
        self.notify(f"\U0001F7E2 OPEN {'SHORT' if d<0 else 'LONG'} <b>{sym}</b> @ {entry:.6g}\n"
                    f"{sig}  vr={feat['vratio']:.1f}x  rv={feat['rv']:.4f}{szs}  open={len(self.positions)}")
        self._save_state()

    def adverse_excursion(self, cs, p):
        """Max adverse move (fraction of entry) over intrabar highs/lows since entry.
        Short -> up-moves hurt (highs); long -> down-moves hurt (lows). Models the
        worst point the position passed through between polls, for liquidation checks."""
        d = p["dir"]; entry = p["entry_px"]; worst = 0.0
        for c in cs:
            if c["T"] <= p["entry_ms"]:     # bar at/before entry -> not part of the hold
                continue
            if c["t"] > now_ms():           # unformed future bar
                continue
            adv = (float(c["h"]) - entry) / entry if d < 0 else (entry - float(c["l"])) / entry
            if adv > worst: worst = adv
        return worst

    def close_pos(self, sym, reason, forced_px=None):
        p = self.positions[sym]
        d = p["dir"]
        if forced_px is not None:           # forced exit at a known price (e.g. liquidation)
            bid = ask = exit_px = forced_px
        else:
            ba = self.best_bid_ask(sym)
            if ba is None: return
            bid, ask = ba
            exit_px = bid if d < 0 else ask # short closes by buying at bid; long sells at ask
        gross = d * (exit_px - p["entry_px"]) / p["entry_px"]
        fee = 2 * MAKER_FEE
        net = gross - fee
        pnl = p.get("notional", NOTIONAL) * net
        self.cum_pnl += pnl; self.n_closed += 1; self.n_win += 1 if net > 0 else 0
        self.n_liq += 1 if reason == "liquidation" else 0
        hold_h = (now_ms() - p["entry_ms"]) / 3600000
        with open(self.trade_csv, "a", newline="") as f:
            csv.writer(f).writerow([iso(now_ms()), sym, "SHORT" if d<0 else "LONG",
                iso(p["entry_ms"]), f"{p['entry_px']:.8g}", f"{exit_px:.8g}", f"{hold_h:.2f}",
                f"{gross*1e4:.1f}", f"{fee*1e4:.1f}", f"{net*1e4:.1f}", f"{pnl:.4f}", reason,
                p["entry_bid"], p["entry_ask"], bid, ask, f"{self.cum_pnl:.4f}"])
        self.log(f"CLOSE {sym:12s} {reason:8s} net={net*1e4:+6.1f}bps pnl=${pnl:+.3f}  "
                 f"cum=${self.cum_pnl:+.2f} trades={self.n_closed} win={self.n_win/max(1,self.n_closed)*100:.0f}%")
        emoji = "\U0001F534" if net <= 0 else "\U0001F535"       # red loss / blue win
        self.notify(f"{emoji} CLOSE <b>{sym}</b> ({reason})\n"
                    f"net={net*1e4:+.1f}bps  pnl=${pnl:+.3f}  hold={hold_h:.1f}h\n"
                    f"cum=${self.cum_pnl:+.2f}  trades={self.n_closed}  win={self._winrate():.0f}%")
        del self.positions[sym]
        self._save_state()

    # ---------- main cycle ----------
    def cycle(self):
        fsign = self.funding_signs()
        # 1) exits first (free up dedup slots)
        for sym in list(self.positions.keys()):
            p = self.positions[sym]
            try:
                cs = self.candles(sym, self.win + 5)
                feat = self.features(cs)
            except Exception as e:
                self.log(f"WARN candles {sym}: {e}"); continue
            # 0) isolated-margin liquidation: forced exit if the intrabar adverse move
            #    since entry crossed the liquidation threshold (1/L - maintenance margin).
            #    Priority over reclaim/backstop since it happens intrabar, first.
            if self.liq_move and self.adverse_excursion(cs, p) >= self.liq_move:
                liq_px = (p["entry_px"] * (1 + self.liq_move) if p["dir"] < 0
                          else p["entry_px"] * (1 - self.liq_move))
                try: self.close_pos(sym, "liquidation", forced_px=liq_px)
                except Exception as e: self.log(f"WARN liq {sym}: {e}")
                continue
            reason = self.exit_reason(p, feat)
            if reason:
                try: self.close_pos(sym, reason)
                except Exception as e: self.log(f"WARN close {sym}: {e}")
        # 2) entries
        n_sig = 0
        for sym, tier in self.universe.items():
            if tier not in self.tiers: continue
            if sym in self.positions: continue
            if len(self.positions) >= MAX_POSITIONS: break
            try:
                feat = self.features(self.candles(sym, self.win + 5))
            except Exception:
                continue
            if not self.entry_ok(feat, fsign, sym): continue
            n_sig += 1
            try: self.open_pos(sym, feat["brk"], feat)
            except Exception as e: self.log(f"WARN open {sym}: {e}")
        self.log(f"cycle done: {n_sig} new signals, {len(self.positions)} open, "
                 f"cum=${self.cum_pnl:+.2f}, {self.n_closed} closed, {self.n_liq} liq")

    def run(self):
        lev_s = (f"lev={LEVERAGE}x liq@{self.liq_move*100:.1f}%" if self.liq_move
                 else "lev=off (no liquidation)")
        trig_s = f"trig={self.trigger}" + (f"(z>={BOLL_K},{BOLL_HOURS}h)" if self.trigger == "bollinger" else "")
        trig_s += "  size=ats" if self.size_by_ats else ""
        self.log(f"=== paper bot [{self.interval}] starting | notional=${NOTIONAL} maker_fee={MAKER_FEE*1e4}bps "
                 f"backstop={BACKSTOP_HRS}h maxpos={MAX_POSITIONS} tiers={'+'.join(self.tiers)} {trig_s} {lev_s} ===")
        self.notify(f"\U0001F916 bot started ({trig_s or 'trig=breakout'}, tiers={'+'.join(self.tiers)})\n"
                    f"resuming: cum=${self.cum_pnl:+.2f}  open={len(self.positions)}  closed={self.n_closed}")
        self.load_universe()
        self.calibrate()
        while True:
            # align to next bar close + offset
            nb = (now_ms() // self.bar_ms + 1) * self.bar_ms
            sleep_s = (nb - now_ms()) / 1000 + POLL_OFFSET_S
            time.sleep(max(1, sleep_s))
            t0 = time.time()
            try:
                self.cycle()
            except Exception as e:
                self.log(f"ERROR cycle: {e}")
                self.notify(f"⚠️ cycle error: {e}")
            self._maybe_daily_summary()
            # refresh universe/tiers once a day
            if int(time.time()) % 86400 < self.bar_min * 60:
                try: self.load_universe()
                except Exception: pass
            self.log(f"cycle took {time.time()-t0:.1f}s")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--interval", choices=["5m", "15m"], required=True)
    ap.add_argument("--datadir", default=None)
    ap.add_argument("--notional", type=float, default=None)
    ap.add_argument("--leverage", type=float, default=None,
                    help="isolated-margin leverage (default 3x; 0 disables liquidation modelling)")
    ap.add_argument("--maint-margin", type=float, default=None,
                    help="maintenance-margin fraction (default 0.05)")
    ap.add_argument("--tiers", default="HIGH,MID",
                    help="liquidity tiers to trade, comma-separated (default HIGH,MID; "
                         "Phase 2 finding: 'MID' alone is the OOS-validated config)")
    ap.add_argument("--trigger", choices=["breakout", "bollinger"], default="breakout",
                    help="entry trigger (Phase 3: 'bollinger' |z|>=2.5 beat the range-breakout OOS)")
    ap.add_argument("--size-by-ats", action="store_true",
                    help="scale notional by the spike's avg-trade-size ratio (whale-vs-crowd conviction)")
    ap.add_argument("--poll-offset", type=int, default=None,
                    help=f"seconds after bar close to start the cycle (default {POLL_OFFSET_S}). "
                         "Stagger this across arms so they don't all hit the API at the same "
                         "instant. Keep it small: the serial scan already spreads real order "
                         "placement 20-200s past the bar, so offsets in that band change nothing "
                         "material, but a large one would shift entry prices and delay reclaim "
                         "exits, breaking comparability with the existing history.")
    a = ap.parse_args()
    if a.poll_offset is not None: POLL_OFFSET_S = a.poll_offset
    if a.notional: NOTIONAL = a.notional
    if a.leverage is not None: LEVERAGE = a.leverage
    if a.maint_margin is not None: MAINT_MARGIN = a.maint_margin
    tiers = tuple(t.strip().upper() for t in a.tiers.split(",") if t.strip())
    dd = a.datadir or f"./paper_{a.interval}"
    Bot(a.interval, dd, tiers=tiers, trigger=a.trigger, size_by_ats=a.size_by_ats).run()
