#!/usr/bin/env python3
"""
Wake-watch trader -- trades the wake-up watch's "liquid" signals on Aster perps.

Signals: wake_watch.py (MEXC offers thinning + Aster funding climbing + price flat, from the
basis-trade engine's scam-screen logs, which read MEXC's PUBLIC API -- no MEXC account needed).
Only alerts tagged liquid (Aster 24h volume >= $50k) are taken; the others lost money.

Rule (backtest on Aster prices and funding, 46 liquid signals 28 Oct - 19 Nov 2026, $100 each:
+$236 after costs and funding, +$42 without the best 3, worst -40%, at most 10 open at once):
    long $size at market, isolated, `lev`x
    sell half if it reaches +30%, the rest if it reaches +100%   (TAKE_PROFIT_MARKET triggers)
    whatever is left is sold at market 72h after entry
Once the +30% half has filled, the rest gets a stop at entry (STOP_MARKET, closePosition): backtest
27 Nov on 54 signals, +$432 vs +$387 with no stop, no +100% runner cut (stops at entry..+10% all
~+$430-440; +15% and up start cutting runners). Before that there's no stop: at 2x isolated the
liquidation (~-48%) is the stop, except:
No-progress exit (7 Dec, 75 signals): a trade that hasn't traded +10% above entry by 24h (and hasn't
filled its +30% half) is sold at market. +$650 vs +$506, max drawdown -$53 vs -$91; every 12-30h /
+5-12% variant beat the live rule. Losers almost never got going (median peak +5%).
Size by volatility: the coin's mean hourly high/low range over the last 24h, against the past signals'
(backtest seed + every live entry): low third skipped, middle 1x, high third 1.5x of `size`. The quietest third
lost money both on the first 75 signals and on 1,027 signals rebuilt from Aster history 2023-26 (-$0.46/trade;
the high third +$1.76, analysis/wake_history.py). /wl volsize on|off.
Both apply to trades opened after 7 Dec 2026 only.
Protective stop (trades opened from 11 Dec 2026): a STOP_MARKET from entry at the highest of -30%, 5% above
liquidation, entry once the +30% half has sold, and 35% under the highest mark; only ever raised. Before it
the 2x liquidation (~-47%) was the stop: 3 live liquidations at -$47 each (see LOSS_STOP). Aster rejects LIMIT sells more than
10% above the mark (PERCENT_PRICE), so the take-profits are trigger orders resting on Aster;
they fire even while this service is down.

Every trade is either paper (Aster marks, no orders) or live; the mode is chosen per trade at entry
from the settings, so switching mode never touches open trades. Live trading needs its OWN Aster
account: the basis bot shorts Aster perps in one-way mode and a long in the same account on the
same coin would net against its hedge. A coin that already has a position this trader didn't open
is never traded.

Control: /wl in @Hyperfadebot (telegram_monitor.py) writes settings.json and request files here.
Brake: once realised LIVE net falls halt_loss below its peak, new live entries stop until /wl resume
(which starts a fresh peak from the net at that moment).

  python3 wake_live.py --datadir ./wakelive               # run
  python3 wake_live.py --datadir ./wakelive --probe       # check keys, balance, positions; no orders
Env: WAKE_ASTER_SIGNER (API agent wallet address), WAKE_ASTER_KEY (its private key).
"""
import argparse
import csv
import json
import logging
import os
import threading
import time
import urllib.parse
from decimal import ROUND_DOWN, ROUND_UP, Decimal
from pathlib import Path

import requests

import telegram_notify as tg

log = logging.getLogger("wake_live")

HOUR_MS = 3_600_000
WAKE_DIR = os.environ.get("WAKE_DATADIR", "/opt/hyperdata/wakewatch")
ASTER = "https://fapi.asterdex.com"
LEGS = ((0.5, 0.30), (0.5, 1.00))      # (fraction of the position, take-profit level)
HOLD_H = 72
BE_STOP = 0.0                           # the second half's stop vs entry, once the +30% half has filled
MAX_SIGNAL_AGE_MIN = 45                 # sweeps are hourly; anything older is a restart backlog
MAX_CHASE = 0.05                        # skip if Aster's ask is > 5% above the signal's mark
PAPER_FEE = 0.0004                      # Aster taker, per side (paper P&L)
LOOP_S = 30
COSTS_S = 600                           # open live trades: funding/fees re-read from Aster this often
NOPROG_H, NOPROG_PEAK = 24, 0.10         # out at 24h if it never traded +10% above entry (before the +30% half)
# Protective stop (trades opened from 11 Dec 2026): one STOP_MARKET (closePosition, on the mark) from entry on,
# at the highest of: 30% under entry, 5% above the liquidation price, entry once the +30% half has sold, and
# 35% under the highest mark since entry. Only ever moved up. Backtest 11 Dec, 91 liquid signals: +$525 vs
# +$482, worst trade -$30 vs -$48, no liquidations; tighter stops/trails, or a trail instead of the +100%
# take-profit, all did worse (analysis/wake_exit_rules.py).
LOSS_STOP = 0.30
TRAIL = 0.35
LIQ_BUFFER = 0.05
STOP_MOVE_MIN = 0.01                     # re-place the stop only when it rises by >= 1% of entry
SIZE_TIERS = (0.0, 1.0, 1.5)             # x size, by the coin's 24h mean hourly high/low range: low/mid/high third (0 = skip)
# the range of the 75 backtest signals (28 Oct - 5 Dec 2026); live entries are added, cutoffs = its terciles
RANGE_SEED = (0.0656, 0.0119, 0.0732, 0.1162, 0.0992, 0.0660, 0.0946, 0.0517, 0.0745, 0.0091, 0.0354, 0.1067, 0.0474,
              0.0327, 0.0589, 0.1456, 0.0307, 0.0679, 0.0230, 0.0245, 0.0235, 0.0201, 0.0294, 0.0280, 0.0149, 0.0246,
              0.0401, 0.0517, 0.1082, 0.0136, 0.1242, 0.0094, 0.1128, 0.0206, 0.0535, 0.0150, 0.0419, 0.0570, 0.0665,
              0.0701, 0.0094, 0.0602, 0.0255, 0.1106, 0.0115, 0.0213, 0.0681, 0.0510, 0.0198, 0.0313, 0.0999, 0.0073,
              0.1032, 0.0404, 0.2325, 0.0267, 0.0395, 0.0576, 0.0262, 0.0677, 0.0475, 0.2629, 0.2375, 0.0367, 0.0768,
              0.0632, 0.0244, 0.0535, 0.0442, 0.0299, 0.0450, 0.1149, 0.0705, 0.0463, 0.3640)
DEFAULTS = {"enabled": True, "mode": "paper", "size": 100.0, "lev": 2, "max_open": 10,
            "halt_loss": 250.0, "trigger": "MARK_PRICE"}
TRADE_COLS = ["signal_ms", "symbol", "mode", "entry", "qty", "notional", "opened_ms", "closed_ms",
              "reason", "legs_hit", "exit_px", "price_pnl", "fees", "funding", "net"]

# ---------------------------------------------------------------- Aster (v3, EIP-712 signed)
_TYPED = {
    "types": {"EIP712Domain": [{"name": "name", "type": "string"}, {"name": "version", "type": "string"},
                               {"name": "chainId", "type": "uint256"},
                               {"name": "verifyingContract", "type": "address"}],
              "Message": [{"name": "msg", "type": "string"}]},
    "primaryType": "Message",
    "domain": {"name": "AsterSignTransaction", "version": "1", "chainId": 1666,
               "verifyingContract": "0x0000000000000000000000000000000000000000"},
}
_nonce_lock = threading.Lock()
_last_nonce = 0


def _nonce():
    """Strictly increasing microsecond nonce (Aster rejects anything below its recent minimum)."""
    global _last_nonce
    with _nonce_lock:
        _last_nonce = max(int(time.time() * 1_000_000), _last_nonce + 1)
        return _last_nonce


class AsterError(Exception):
    def __init__(self, msg, code=None, ambiguous=False):
        super().__init__(f"aster: {msg}" + (f" (code {code})" if code is not None else ""))
        self.code, self.ambiguous = code, ambiguous


def D(v):
    return Decimal(str(v)) if v not in (None, "") else Decimal(0)


class Aster:
    def __init__(self, signer=None, key=None, base=ASTER):
        self.signer, self.key, self.base = signer, key, base
        self.s = requests.Session()
        self.s.headers["User-Agent"] = "wake-live"
        self._specs, self._specs_at = {}, 0

    @property
    def can_trade(self):
        return bool(self.signer and self.key)

    def _sign(self, params):
        from eth_account import Account
        from eth_account.messages import encode_typed_data
        p = dict(params)
        p["nonce"], p["signer"] = str(_nonce()), self.signer
        msg = encode_typed_data(full_message={**_TYPED, "message": {"msg": urllib.parse.urlencode(p)}})
        sig = Account.sign_message(msg, private_key=self.key).signature.hex()
        p["signature"] = sig if sig.startswith("0x") else "0x" + sig
        return p

    def req(self, method, path, params=None, signed=False, order=False):
        params = {k: v for k, v in (params or {}).items() if v is not None}
        if signed:
            if not self.can_trade:
                raise AsterError("no WAKE_ASTER_SIGNER / WAKE_ASTER_KEY configured")
            params = self._sign(params)
        body = urllib.parse.urlencode(params)
        url = self.base + path
        try:
            if method == "GET":
                r = self.s.get(url + ("?" + body if body else ""), timeout=15)
            else:
                r = self.s.request(method, url, data=body, timeout=15,
                                   headers={"Content-Type": "application/x-www-form-urlencoded"})
        except requests.RequestException as e:
            raise AsterError(f"transport {e!r}", ambiguous=order) from e
        if r.status_code in (418, 429):
            time.sleep(2)
            raise AsterError(f"rate limited HTTP {r.status_code}")
        if r.status_code >= 500:
            raise AsterError(f"HTTP {r.status_code}: {r.text[:200]}", ambiguous=order)
        try:
            p = r.json()
        except ValueError:
            raise AsterError(f"non-JSON HTTP {r.status_code}: {r.text[:200]}", ambiguous=order)
        if isinstance(p, dict) and (r.status_code >= 400 or ("msg" in p and p.get("code") not in (None, 0, 200, "200"))):
            raise AsterError(p.get("msg", r.text[:200]), p.get("code"))
        return p

    # market data
    def specs(self):
        """symbol -> (tick, step, min_notional), refreshed every 6h."""
        if time.time() - self._specs_at > 6 * 3600 or not self._specs:
            out = {}
            for s in self.req("GET", "/fapi/v3/exchangeInfo")["symbols"]:
                if s.get("status") != "TRADING":
                    continue
                f = {x["filterType"]: x for x in s.get("filters", [])}
                tick = D(f.get("PRICE_FILTER", {}).get("tickSize"))
                step = D(f.get("MARKET_LOT_SIZE", {}).get("stepSize") or f.get("LOT_SIZE", {}).get("stepSize"))
                if tick > 0 and step > 0:
                    out[s["symbol"]] = (tick, step, D(f.get("MIN_NOTIONAL", {}).get("notional") or 5))
            self._specs, self._specs_at = out, time.time()
        return self._specs

    def premium(self):
        """symbol -> (mark, predicted funding rate, next funding time ms)."""
        return {r["symbol"]: (float(r["markPrice"]), float(r.get("lastFundingRate") or 0),
                              int(r.get("nextFundingTime") or 0))
                for r in self.req("GET", "/fapi/v3/premiumIndex") if float(r.get("markPrice") or 0) > 0}

    def book(self, sym):
        r = self.req("GET", "/fapi/v3/ticker/bookTicker", {"symbol": sym})
        return float(r["bidPrice"]), float(r["askPrice"])

    # account
    def positions(self):
        rows = [p for p in self.req("GET", "/fapi/v3/positionRisk", signed=True) if D(p.get("positionAmt")) != 0]
        self.liq = {p["symbol"]: float(p.get("liquidationPrice") or 0) for p in rows}
        return {p["symbol"]: D(p["positionAmt"]) for p in rows}

    def force_orders(self, sym, start_ms):
        """Aster's liquidation orders on this account for sym since start_ms."""
        return self.req("GET", "/fapi/v3/forceOrders", {"symbol": sym, "startTime": str(int(start_ms))}, signed=True)

    def cancel(self, sym, oid):
        return self.req("DELETE", "/fapi/v3/order", {"symbol": sym, "orderId": oid}, signed=True)

    def available(self):
        for b in self.req("GET", "/fapi/v3/balance", signed=True):
            if b.get("asset") == "USDT":
                return float(b.get("availableBalance") or b.get("maxWithdrawAmount") or 0)
        return 0.0

    def open_orders(self):
        return self.req("GET", "/fapi/v3/openOrders", signed=True)

    def order(self, **p):
        return self.req("POST", "/fapi/v3/order", {"newOrderRespType": "RESULT", **p}, signed=True, order=True)

    def get_order(self, sym, oid=None, cid=None):
        try:
            return self.req("GET", "/fapi/v3/order", {"symbol": sym, "orderId": oid, "origClientOrderId": cid},
                            signed=True)
        except AsterError as e:
            if str(e.code) == "-2013":            # order does not exist
                return None
            raise

    def cancel_all(self, sym):
        return self.req("DELETE", "/fapi/v3/allOpenOrders", {"symbol": sym}, signed=True)

    def setup(self, sym, lev):
        for path, p in (("/fapi/v3/marginType", {"symbol": sym, "marginType": "ISOLATED"}),
                        ("/fapi/v3/leverage", {"symbol": sym, "leverage": str(int(lev))})):
            try:
                self.req("POST", path, p, signed=True)
            except AsterError as e:
                if str(e.code) != "-4046" and "no need" not in str(e).lower():
                    raise

    def klines(self, sym, interval, start_ms=None, end_ms=None, limit=500):
        p = {"symbol": sym, "interval": interval, "limit": str(limit)}
        if start_ms:
            p["startTime"] = str(int(start_ms))
        if end_ms:
            p["endTime"] = str(int(end_ms))
        return self.req("GET", "/fapi/v1/klines", p)

    def income(self, sym, start_ms, end_ms):
        return self.req("GET", "/fapi/v3/income", {"symbol": sym, "startTime": str(int(start_ms)),
                                                   "endTime": str(int(end_ms)), "limit": "1000"}, signed=True)


def stop_level(entry, hi, liq=0.0, half_sold=False):
    """(price, label) of the protective stop: the highest of the four floors (see LOSS_STOP)."""
    px, kind = entry * (1 - LOSS_STOP), f"stop -{LOSS_STOP:.0%}"
    if liq and liq * (1 + LIQ_BUFFER) > px:
        px, kind = liq * (1 + LIQ_BUFFER), "stop above liquidation"
    if half_sold and entry * (1 + BE_STOP) > px:
        px, kind = entry * (1 + BE_STOP), "stop at entry after +30%"
    if hi * (1 - TRAIL) > px:
        px, kind = hi * (1 - TRAIL), f"trailing stop ({TRAIL:.0%} under the high)"
    return px, kind


def floor_to(x, step):
    return (D(x) / step).to_integral_value(rounding=ROUND_DOWN) * step


def ceil_to(x, step):
    return (D(x) / step).to_integral_value(rounding=ROUND_UP) * step


# ---------------------------------------------------------------- files shared with /wl
def _read_json(path, default):
    try:
        return json.loads(Path(path).read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def _write_json(path, obj):
    path = Path(path)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(obj, indent=1))
    tmp.replace(path)


def load_settings(datadir):
    return {**DEFAULTS, **_read_json(Path(datadir) / "settings.json", {})}


def save_settings(datadir, **changes):
    Path(datadir).mkdir(parents=True, exist_ok=True)
    cur = _read_json(Path(datadir) / "settings.json", {})
    cur.update(changes)
    _write_json(Path(datadir) / "settings.json", cur)
    return load_settings(datadir)


def add_request(datadir, action, sym=None):
    d = Path(datadir) / "requests"
    d.mkdir(parents=True, exist_ok=True)
    _write_json(d / f"{time.time_ns()}.json", {"action": action, "sym": sym})


def live_drawdown(datadir, from_ms=0):
    """(net, peak) of closed LIVE trades in close order. The peak only counts closes at or after from_ms
    (set by /wl resume), starting from the net at that moment; before any resume it starts at 0."""
    rows = sorted((r for r in closed_trades(datadir) if r["mode"] == "live"), key=lambda r: int(r["closed_ms"] or 0))
    net = 0.0
    peak = None
    for r in rows:
        if peak is None and int(r["closed_ms"] or 0) >= from_ms:
            peak = net
        net += float(r["net"])
        if peak is not None:
            peak = max(peak, net)
    return net, (net if peak is None else peak)


def closed_trades(datadir):
    try:
        with open(Path(datadir) / "wake_live_trades.csv", newline="") as f:
            return list(csv.DictReader(f))
    except FileNotFoundError:
        return []


# ---------------------------------------------------------------- the trader
class Trader:
    def __init__(self, datadir, wake_dir=WAKE_DIR, aster=None, notify=None, clock=time.time):
        self.dir = Path(datadir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.wake_dir = Path(wake_dir)
        self.ax = aster or Aster(os.environ.get("WAKE_ASTER_SIGNER"), os.environ.get("WAKE_ASTER_KEY"))
        self.notify = notify or tg.send
        self.clock = clock
        self.state_file = self.dir / "wake_live.json"
        self.trades_file = self.dir / "wake_live_trades.csv"
        self._warned = set()

    def now_ms(self):
        return int(self.clock() * 1000)

    def load(self):
        st = _read_json(self.state_file, {})
        st.setdefault("trades", {})
        st.setdefault("seen", {})
        st.setdefault("start_ms", self.now_ms())     # never back-fill signals from before the first start
        st.setdefault("halted", None)
        st.setdefault("foreign", [])
        return st

    def save(self, st):
        _write_json(self.state_file, st)

    def warn_once(self, key, msg):
        if key not in self._warned:
            self._warned.add(key)
            self.notify(msg)

    # ---- signals
    def signals(self):
        """(key, sym, signal_ms, mark) for the wake watch's currently-followed liquid alerts."""
        st = _read_json(self.wake_dir / "wake_watch.json", {})
        return [(f"{s}|{int(x['ts'])}", s, int(x["ts"]), float(x["entry"]))
                for s, x in (st.get("active") or {}).items() if x.get("liquid")]

    # ---- one pass
    def step(self):
        st, cfg, now = self.load(), load_settings(self.dir), self.now_ms()
        requests_ = self._take_requests()
        for r in requests_:
            if r.get("action") == "resume":
                st["halted"] = None
                st["brake_from_ms"] = now
                self.notify("▶️ wake live: brake cleared, live entries re-enabled")
        prem = self.ax.premium()
        live = {s: t for s, t in st["trades"].items() if t["mode"] == "live"}
        pos = oo = None
        if live or (cfg["mode"] == "live" and self.ax.can_trade):
            pos = self.ax.positions()
            st["foreign"] = sorted(s for s in pos if s not in live)
        if live:
            oo = {str(o["orderId"]) for o in self.ax.open_orders()}
        close_req = {r.get("sym") for r in requests_ if r.get("action") == "close"}
        close_all = any(r.get("action") == "closeall" for r in requests_)
        for sym, t in list(st["trades"].items()):
            force = close_all or sym in close_req
            try:
                if t["mode"] == "paper":
                    self._paper(st, sym, t, prem, now, force)
                else:
                    self._live(st, sym, t, prem, pos, oo, now, force)
            except AsterError as e:
                self.notify(f"⚠️ wake live {sym}: {e} — retrying next pass")
        for sym, t in st["trades"].items():           # marks for /wl's unrealised P&L (the monitor has no keys)
            if t["mode"] == "live" and t.get("entry") and sym in prem:
                t["last"] = prem[sym][0]
                if pos is not None:
                    t["rem_qty"] = format(pos.get(sym, D(0)), "f")
        self._new_signals(st, cfg, prem, pos, now)
        self.save(st)

    def _take_requests(self):
        out = []
        d = self.dir / "requests"
        for f in sorted(d.glob("*.json")) if d.exists() else []:
            out.append(_read_json(f, {}))
            f.unlink(missing_ok=True)
        return out

    # ---- entries
    def _new_signals(self, st, cfg, prem, pos, now):
        for key, sym, ts, mark in self.signals():
            if key in st["seen"]:
                continue
            st["seen"][key] = now
            if ts < st["start_ms"] - HOUR_MS:
                continue                                   # from before this trader existed
            why = self._skip_reason(st, cfg, sym, ts, mark, prem, pos, now)
            if why:
                if cfg["enabled"]:                         # paused with /wl off: skip quietly
                    self.notify(f"⏭ wake live skipped {sym}: {why}")
                continue
            try:
                if cfg["mode"] == "live":
                    self._open_live(st, cfg, sym, ts, mark, now)
                else:
                    self._open_paper(st, cfg, sym, ts, prem, now)
            except AsterError as e:
                self.notify(f"⚠️ wake live could not open {sym}: {e}")
        cutoff = now - 30 * 24 * HOUR_MS
        st["seen"] = {k: v for k, v in st["seen"].items() if v >= cutoff}

    def _skip_reason(self, st, cfg, sym, ts, mark, prem, pos, now):
        if not cfg["enabled"]:
            return "entries are off (/wl on)"
        if (now - ts) / 60_000 > MAX_SIGNAL_AGE_MIN:
            return f"signal is {(now - ts) / 60_000:.0f} min old"
        if sym in st["trades"]:
            return "already open"
        if len(st["trades"]) >= int(cfg["max_open"]):
            return f"{len(st['trades'])} open, the cap is {int(cfg['max_open'])}"
        if sym not in self.ax.specs() or sym not in prem:
            return "not tradable on Aster"
        if cfg["mode"] == "live":
            if not self.ax.can_trade:
                return "live mode but no Aster key configured"
            if st["halted"]:
                return f"brake on since {st['halted']} (/wl resume)"
            if pos is not None and sym in pos:
                return "this Aster account already holds a position in it that this trader didn't open"
        if prem[sym][0] > mark * (1 + MAX_CHASE):
            return f"Aster mark {prem[sym][0]:.6g} already {prem[sym][0] / mark - 1:+.0%} above the signal"
        return None

    def _range24(self, sym, now):
        """Mean (high/low - 1) of the last 24 closed 1h bars, or None if Aster didn't answer."""
        try:
            k = self.ax.klines(sym, "1h", end_ms=now - 1, limit=25)
        except Exception as e:                           # sizing only: never block an entry on it
            log.warning(f"{sym} klines failed: {e}")
            return None
        k = [b for b in k if int(b[6]) < now][-24:] if k else []
        if len(k) < 12:
            return None
        return sum(float(b[2]) / float(b[3]) - 1 for b in k if float(b[3]) > 0) / len(k)

    def _size(self, st, cfg, sym, now):
        """(dollar size, its tier label) for a new entry: the coin's 24h hourly range against past signals."""
        base = float(cfg["size"])
        if not cfg.get("vol_sizing", True):
            return base, ""
        rng = self._range24(sym, now)
        if rng is None:
            return base, "range n/a, base size"
        hist = sorted(list(RANGE_SEED) + st.setdefault("ranges", []))
        lo, hi = hist[len(hist) // 3], hist[2 * len(hist) // 3]
        st["ranges"].append(round(rng, 5))
        i = 0 if rng < lo else 1 if rng < hi else 2
        if not SIZE_TIERS[i]:
            return 0.0, f"24h range {rng:.1%}/h: quietest third, skipped (that third lost money in backtests)"
        return base * SIZE_TIERS[i], f"24h range {rng:.1%}/h: {('low', 'mid', 'high')[i]} third, {SIZE_TIERS[i]:g}x"

    def _peak(self, sym, t, now):
        """Highest trade price since entry (Aster 5m bars), falling back to the marks this trader saw."""
        hi = t.get("hi") or t["entry"]
        try:
            k = self.ax.klines(sym, "5m", start_ms=t["opened_ms"], end_ms=now, limit=500)
            if k:
                hi = max(hi, max(float(b[2]) for b in k))
        except Exception as e:
            log.warning(f"{sym} klines failed: {e}")
        return hi

    def _open_paper(self, st, cfg, sym, ts, prem, now):
        px = prem[sym][0]
        size, why = self._size(st, cfg, sym, now)
        if size <= 0:
            self.notify(f"⏭ wake paper skipped {sym}: {why}")
            return
        t = {"mode": "paper", "signal_ms": ts, "opened_ms": now, "entry": px, "notional": size, "size_why": why, "noprog_rule": True,
             "trail_rule": True, "qty": size / px, "left": 1.0, "legs": [{"frac": f, "lv": lv, "hit": False} for f, lv in LEGS],
             "realised": 0.0, "funding": 0.0, "next_fund": prem[sym][2], "rate": prem[sym][1], "last": px, "hi": px}
        st["trades"][sym] = t
        self.notify(f"📝 wake paper BUY {sym} ${t['notional']:.0f} @ {px:.6g}" + (f" ({why})" if why else "")
                    + f" · half off +30% @ {px * 1.3:.6g}, rest +100% @ {px * 2:.6g}, "
                    f"out at {NOPROG_H}h if never +{NOPROG_PEAK:.0%}, else 72h · stop {px * (1 - LOSS_STOP):.6g} (-{LOSS_STOP:.0%}), "
                    f"trailing {TRAIL:.0%} under the high")

    def _open_live(self, st, cfg, sym, ts, mark, now):
        tick, step, min_not = self.ax.specs()[sym]
        (size, why), lev = self._size(st, cfg, sym, now), int(cfg["lev"])
        if size <= 0:
            self.notify(f"⏭ wake live skipped {sym}: {why}")
            return
        avail = self.ax.available()
        if avail < 1.15 * size / lev:
            self.notify(f"⏭ wake live skipped {sym}: ${avail:.0f} available, needs ${1.15 * size / lev:.0f} "
                        f"(${size:.0f} at {lev}x + 15%)")
            return
        _, ask = self.ax.book(sym)
        qty = floor_to(size / ask, step)
        if qty * D(ask) < min_not:
            self.notify(f"⏭ wake live skipped {sym}: ${size:.0f} is below Aster's minimum order")
            return
        self.ax.setup(sym, lev)
        cid = f"wk-{sym}-{ts // 1000}"[:36]
        st["trades"][sym] = {"mode": "live", "status": "opening", "cid": cid, "signal_ms": ts, "opened_ms": now,
                             "lev": lev, "notional": size, "trigger": cfg["trigger"], "size_why": why,
                             "noprog_rule": True, "trail_rule": True}
        self.save(st)                                   # a crash from here on is recovered by client id
        try:
            r = self.ax.order(symbol=sym, side="BUY", type="MARKET", quantity=format(qty, "f"), newClientOrderId=cid)
        except AsterError as e:
            if not e.ambiguous:
                del st["trades"][sym]
                raise
            r = self.ax.get_order(sym, cid=cid)
            if r is None:
                del st["trades"][sym]
                raise
        self._filled_entry(st, sym, r)

    def _filled_entry(self, st, sym, r):
        t = st["trades"][sym]
        qty, px = D(r.get("executedQty")), float(r.get("avgPrice") or 0)
        if qty <= 0 or px <= 0:
            if r.get("status") in ("NEW", "PARTIALLY_FILLED"):
                return                                   # still working; checked again next pass
            del st["trades"][sym]
            self.notify(f"⚠️ wake live {sym}: entry order {r.get('status')} with no fill — nothing opened")
            return
        t.update(status="open", entry=px, qty=format(qty, "f"), notional=float(qty) * px,
                 legs=[{"frac": f, "lv": lv, "oid": None, "filled": False} for f, lv in LEGS])
        self._place_legs(sym, t)
        t["hi"] = px
        if t.get("trail_rule"):
            self._trail_stop(sym, t, qty)
        self.notify(f"🟢 <b>wake LIVE BUY {sym}</b> {t['qty']} @ {px:.6g} (${t['notional']:.0f}, {t['lev']}x isolated"
                    + (f"; {t['size_why']}" if t.get("size_why") else "") + ")\n"
                    f"  take-profits: half @ {px * 1.3:.6g} (+30%), rest @ {px * 2:.6g} (+100%) · "
                    f"out at {NOPROG_H}h if it never trades {px * (1 + NOPROG_PEAK):.6g} (+{NOPROG_PEAK:.0%}) · "
                    + (f"stop {px * (1 - LOSS_STOP):.6g} (-{LOSS_STOP:.0%}), trailing {TRAIL:.0%} under the high · "
                       if t.get("trail_rule") else "") + f"out by {time.strftime('%a %H:%M', time.gmtime(t['opened_ms'] / 1000 + HOLD_H * 3600))} UTC")

    def _place_legs(self, sym, t):
        tick, step, _ = self.ax.specs()[sym]
        q_all = D(t["qty"])
        for i, leg in enumerate(t["legs"]):
            if leg["filled"] or leg["oid"]:
                continue
            stop = format(ceil_to(t["entry"] * (1 + leg["lv"]), tick), "f")
            last = i == len(t["legs"]) - 1
            p = {"symbol": sym, "side": "SELL", "type": "TAKE_PROFIT_MARKET", "stopPrice": stop,
                 "workingType": t.get("trigger", "MARK_PRICE")}
            if last:
                p["closePosition"] = "true"             # whatever is left
            else:
                q = floor_to(q_all * D(leg["frac"]), step)
                if q <= 0:
                    leg["filled"] = True                 # too small to split: the last leg sells it all
                    continue
                p.update(quantity=format(q, "f"), reduceOnly="true")
            try:
                leg["oid"] = str(self.ax.order(**p)["orderId"])
            except AsterError as e:
                self.warn_once(f"leg{sym}{i}{t['opened_ms']}", f"⚠️ wake live {sym}: could not place the "
                               f"+{leg['lv']:.0%} take-profit ({e}) — retrying every pass")

    def _place_stop(self, sym, t, amt):
        """After the +30% half: the rest gets a STOP_MARKET at entry (closePosition, on the mark). If the
        mark is already at/below it, Aster would reject it (it would trigger at once): sell the rest now."""
        tick, _, _ = self.ax.specs()[sym]
        stop = floor_to(t["entry"] * (1 + BE_STOP), tick)
        t["stop"] = t.get("stop") or {"oid": None, "filled": False, "px": float(stop)}
        try:
            r = self.ax.order(symbol=sym, side="SELL", type="STOP_MARKET", stopPrice=format(stop, "f"),
                              closePosition="true", workingType=t.get("trigger", "MARK_PRICE"))
            t["stop"]["oid"] = str(r["orderId"])
            self.notify(f"🔒 wake LIVE {sym}: +30% half sold — stop on the rest moved to entry ({stop})")
        except AsterError as e:
            if str(e.code) == "-2021":                  # "order would immediately trigger": already below
                self.ax.cancel_all(sym)
                self.ax.order(symbol=sym, side="SELL", type="MARKET", quantity=format(abs(amt), "f"),
                              reduceOnly="true")
                t.update(status="closing", closing_ms=self.now_ms(), reason="stop at entry after +30%")
                self.notify(f"🛑 wake LIVE {sym}: back under entry after the +30% half — sold the rest at market")
            else:
                self.warn_once(f"stop{sym}{t['opened_ms']}", f"⚠️ wake live {sym}: could not place the entry stop "
                               f"({e}) — retrying every pass")

    def _trail_stop(self, sym, t, amt):
        """Keep the protective stop (trail_rule trades) at stop_level(): placed at entry, only ever moved up,
        and only re-placed when it rises by STOP_MOVE_MIN of entry. Aster allows one closePosition stop, so a
        move is cancel-then-place; a failed place leaves oid None and is retried next pass. If the mark is
        already under the new level (Aster: 'would immediately trigger'), sell the rest at market."""
        tick, _, _ = self.ax.specs()[sym]
        liq = (getattr(self.ax, "liq", None) or {}).get(sym, 0.0)
        want, kind = stop_level(t["entry"], t.get("hi") or t["entry"], liq, t["legs"][0]["filled"])
        want = floor_to(want, tick)
        stp = t.get("stop") or {}
        if stp.get("oid") and float(want) < stp.get("px", 0.0) + STOP_MOVE_MIN * t["entry"]:
            return
        old = stp.get("oid")
        if old:
            try:
                self.ax.cancel(sym, old)
            except AsterError:
                r = self.ax.get_order(sym, oid=old)
                if (r or {}).get("status") in ("NEW", "PARTIALLY_FILLED", "FILLED"):
                    return                               # still live (retry next pass) or just filled (seen next pass)
        try:
            r = self.ax.order(symbol=sym, side="SELL", type="STOP_MARKET", stopPrice=format(want, "f"),
                              closePosition="true", workingType=t.get("trigger", "MARK_PRICE"))
        except AsterError as e:
            t["stop"] = {"oid": None, "px": 0.0, "kind": kind, "filled": False}
            if str(e.code) == "-2021":                   # the mark is already below it: sell the rest now
                self.ax.cancel_all(sym)
                self.ax.order(symbol=sym, side="SELL", type="MARKET", quantity=format(abs(amt), "f"),
                              reduceOnly="true")
                t.update(status="closing", closing_ms=self.now_ms(), reason=kind)
                self.notify(f"🛑 wake LIVE {sym}: already under the {kind} ({want}) — sold the rest at market")
            else:
                self.warn_once(f"trail{sym}{t['opened_ms']}{want}", f"⚠️ wake live {sym}: could not place the "
                               f"stop at {want} ({e}) — retrying every pass")
            return
        t["stop"] = {"oid": str(r["orderId"]), "px": float(want), "kind": kind, "filled": False}
        if old and kind != stp.get("kind"):
            self.notify(f"🔒 wake LIVE {sym}: stop raised to {want} ({kind})"
                        + (" — the +30% half sold" if kind.startswith("stop at entry") else ""))

    # ---- managing open trades
    def _paper(self, st, sym, t, prem, now, force):
        if sym in prem:
            px, rate, nxt = prem[sym]
            if t["next_fund"] and nxt > t["next_fund"]:          # a funding print passed: the long pays
                t["funding"] -= t["left"] * t["notional"] * t["rate"]
            prev_hi = t["hi"]
            t.update(last=px, hi=max(t["hi"], px), rate=rate, next_fund=nxt)
            stop = t["entry"] * (1 + BE_STOP)
            if t.get("trail_rule") and t["left"] > 1e-9:
                floor, kind = stop_level(t["entry"], prev_hi, 0.0, t["legs"][0]["hit"])
                if px <= floor:
                    t["realised"] += t["left"] * t["notional"] * (px / t["entry"] - 1)
                    t["left"] = 0.0
                    t["stopped"] = kind
                    self.notify(f"🛑 wake paper {sym}: sold at the {kind} ({floor:.6g})")
            elif t.get("stop_armed") and t["left"] > 1e-9 and px <= stop:
                t["realised"] += t["left"] * t["notional"] * (px / t["entry"] - 1)
                t["left"] = 0.0
                t["stopped"] = True
                self.notify(f"🛑 wake paper {sym}: rest sold at the entry stop")
            for leg in t["legs"]:
                if not leg["hit"] and t["left"] > 1e-9 and px >= t["entry"] * (1 + leg["lv"]):
                    leg["hit"] = True
                    f = min(leg["frac"], t["left"])
                    t["realised"] += f * t["notional"] * leg["lv"]
                    t["left"] -= f
                    t["stop_armed"] = True                    # from the next mark on
                    self.notify(f"💰 wake paper {sym}: sold {f:.0%} at +{leg['lv']:.0%}")
        age_h = (now - t["opened_ms"]) / HOUR_MS
        if (t.get("noprog_rule") and NOPROG_H <= age_h < HOLD_H and not t["legs"][0]["hit"] and not t.get("noprog_ok")
                and t["left"] > 1e-9 and not force):
            if t["hi"] < t["entry"] * (1 + NOPROG_PEAK):
                t["noprog"] = f"no progress: never +{NOPROG_PEAK:.0%} in {NOPROG_H}h (peak {t['hi'] / t['entry'] - 1:+.0%})"
            else:
                t["noprog_ok"] = True
        if t["left"] <= 1e-9 or age_h >= HOLD_H or force or t.get("noprog"):
            t["realised"] += t["left"] * t["notional"] * (t["last"] / t["entry"] - 1)
            stopped = t.get("stopped")
            reason = ((stopped if isinstance(stopped, str) else "stop at entry after +30%") if stopped
                      else "take-profits" if t["left"] <= 1e-9
                      else ("manual" if force and age_h < HOLD_H else t.get("noprog") or "72h"))
            fees = 2 * PAPER_FEE * t["notional"]
            self._record(st, sym, t, now, reason, t["last"], t["realised"], -fees, t["funding"])

    def _live(self, st, sym, t, prem, pos, oo, now, force):
        if t.get("status") == "opening":
            r = self.ax.get_order(sym, cid=t["cid"])
            if r is None:
                del st["trades"][sym]
                self.notify(f"⚠️ wake live {sym}: the entry never reached Aster — nothing opened")
            else:
                self._filled_entry(st, sym, r)
            return
        amt = pos.get(sym, D(0)) if pos is not None else None
        for leg in t["legs"]:
            if leg["oid"] and not leg["filled"] and leg["oid"] not in oo:
                r = self.ax.get_order(sym, oid=leg["oid"])
                status = (r or {}).get("status")
                if status == "FILLED":
                    leg.update(filled=True, px=float(r.get("avgPrice") or 0))
                    self.notify(f"💰 wake LIVE {sym}: take-profit +{leg['lv']:.0%} filled @ {leg['px']:.6g}")
                elif status not in ("NEW", "PARTIALLY_FILLED") and amt:
                    leg["oid"] = None                    # cancelled/expired while still holding: re-place
        stp = t.get("stop")
        if stp and stp.get("oid") and not stp.get("filled") and stp["oid"] not in oo:
            r = self.ax.get_order(sym, oid=stp["oid"])
            if (r or {}).get("status") == "FILLED":
                stp.update(filled=True, px=float(r.get("avgPrice") or 0))
                t["reason"] = stp.get("kind") or "stop at entry after +30%"
                self.notify(f"🛑 wake LIVE {sym}: sold at the {t['reason']} @ {stp['px']:.6g}")
            elif (r or {}).get("status") not in ("NEW", "PARTIALLY_FILLED") and amt:
                stp["oid"] = None                        # cancelled/expired while still holding: re-place
        age_h = (now - t["opened_ms"]) / HOUR_MS
        if sym in prem:
            t["hi"] = max(t.get("hi") or t["entry"], prem[sym][0])
        if (amt and t.get("noprog_rule") and NOPROG_H <= age_h < HOLD_H and not t["legs"][0]["filled"]
                and not t.get("noprog_ok")
                and not t.get("noprog") and not force):
            peak = self._peak(sym, t, now)
            if peak < t["entry"] * (1 + NOPROG_PEAK):
                t["noprog"] = f"no progress: never +{NOPROG_PEAK:.0%} in {NOPROG_H}h (peak {peak / t['entry'] - 1:+.0%})"
            else:
                t["noprog_ok"] = True
        if amt is not None and amt != 0 and not force and age_h < HOLD_H and not t.get("noprog"):
            self._refresh_costs(sym, t, now)
            if any(not lg["filled"] and not lg["oid"] for lg in t["legs"]):
                self._place_legs(sym, t)
            if t.get("trail_rule"):
                self._trail_stop(sym, t, amt)
            elif t["legs"][0]["filled"] and not (t.get("stop") or {}).get("oid"):
                self._place_stop(sym, t, amt)
            return
        if t.get("status") == "closing" and amt:
            if now - t["closing_ms"] < 5 * 60_000:
                return                                   # market sell sent; wait for the position to show flat
        if amt:                                          # 72h (or /wl close): cancel triggers, sell the rest
            self.ax.cancel_all(sym)
            r = self.ax.order(symbol=sym, side="SELL", type="MARKET", quantity=format(abs(amt), "f"),
                              reduceOnly="true")
            t.update(status="closing", closing_ms=now, exit_px=float(r.get("avgPrice") or 0),
                     reason="manual" if force and age_h < HOLD_H else t.get("noprog") or "72h")
            if t.get("noprog"):
                self.notify(f"⏹ wake LIVE {sym}: {t['noprog']} — sold at market")
            return
        # flat on the venue: take-profits done, the 72h sell landed, or it was liquidated / closed by hand
        if amt is None:
            return
        self.ax.cancel_all(sym)
        if "reason" not in t:
            t["reason"] = "take-profits" if all(lg["filled"] for lg in t["legs"]) else self._closed_elsewhere(sym, t)
        inc = self.ax.income(sym, t["opened_ms"] - 60_000, now + 60_000)
        by = {}
        for x in inc:
            by[x.get("incomeType")] = by.get(x.get("incomeType"), 0.0) + float(x.get("income") or 0)
        price = by.pop("REALIZED_PNL", 0.0)
        fees = by.pop("COMMISSION", 0.0)
        funding = by.pop("FUNDING_FEE", 0.0)
        price += sum(by.values())                        # e.g. INSURANCE_CLEAR on a liquidation
        exit_px = t.get("exit_px") or next((lg.get("px") for lg in reversed(t["legs"]) if lg.get("px")), None) \
            or (prem.get(sym, (0,))[0])
        self._record(st, sym, t, now, t["reason"], exit_px, price, fees, funding)

    def _closed_elsewhere(self, sym, t):
        """Flat on Aster without this trader's exits: Aster's liquidation orders tell a liquidation from a
        close by hand (Aster web/app)."""
        try:
            liq = self.ax.force_orders(sym, t["opened_ms"])
        except Exception as e:                           # labelling only
            log.warning(f"{sym} forceOrders failed: {e}")
            return "closed on Aster (liquidated or by hand)"
        return "liquidated" if liq else "closed by hand on Aster"

    def _refresh_costs(self, sym, t, now):
        """Funding and commission paid so far on an open live trade (Aster income history), for /wl."""
        if now - t.get("costs_ms", 0) < COSTS_S * 1000:
            return
        try:
            inc = self.ax.income(sym, t["opened_ms"] - 60_000, now + 60_000)
        except Exception as e:                          # display only: never block trading on it
            log.warning(f"{sym} income read failed: {e}")
            return
        by = {}
        for x in inc:
            by[x.get("incomeType")] = by.get(x.get("incomeType"), 0.0) + float(x.get("income") or 0)
        t.update(funding=by.get("FUNDING_FEE", 0.0), fees=by.get("COMMISSION", 0.0), costs_ms=now)

    def _record(self, st, sym, t, now, reason, exit_px, price, fees, funding):
        net = price + fees + funding
        legs_hit = sum(bool(lg.get("hit") or lg.get("filled") and lg.get("px")) for lg in t["legs"])
        row = {"signal_ms": t["signal_ms"], "symbol": sym, "mode": t["mode"], "entry": f"{t['entry']:.6g}",
               "qty": t["qty"], "notional": f"{t['notional']:.2f}", "opened_ms": t["opened_ms"], "closed_ms": now,
               "reason": reason, "legs_hit": legs_hit, "exit_px": f"{exit_px:.6g}" if exit_px else "",
               "price_pnl": f"{price:.2f}", "fees": f"{fees:.2f}", "funding": f"{funding:.2f}", "net": f"{net:.2f}"}
        new = not self.trades_file.exists()
        with open(self.trades_file, "a", newline="") as f:
            w = csv.DictWriter(f, fieldnames=TRADE_COLS)
            if new:
                w.writeheader()
            w.writerow(row)
        del st["trades"][sym]
        tag = "LIVE" if t["mode"] == "live" else "paper"
        self.notify(f"🏁 wake {tag} {sym} closed ({reason}) after {(now - t['opened_ms']) / HOUR_MS:.0f}h: "
                    f"<b>${net:+.2f}</b> (price {price:+.2f}, fees {fees:+.2f}, funding {funding:+.2f})\n"
                    f"{totals_line(self.dir, t['mode'])}")
        if t["mode"] == "live" and not st["halted"]:
            cfg = load_settings(self.dir)
            tot, peak = live_drawdown(self.dir, st.get("brake_from_ms", 0))
            if tot - peak <= -float(cfg["halt_loss"]):
                st["halted"] = time.strftime("%d %b %H:%M UTC", time.gmtime(now / 1000))
                self.notify(f"🛑 wake live brake: live net ${tot:+.0f} is ${peak - tot:.0f} below its peak ${peak:+.0f} "
                            f"(brake ${float(cfg['halt_loss']):.0f}). "
                            f"No new live entries; open trades still run their exits. /wl resume to re-enable.")


# ---------------------------------------------------------------- reporting (/wl)
def totals_line(datadir, mode):
    rows = [r for r in closed_trades(datadir) if r["mode"] == mode]
    if not rows:
        return f"{mode}: no closed trades yet"
    net = [float(r["net"]) for r in rows]
    fund = sum(float(r.get("funding") or 0) for r in rows)
    fees = sum(float(r.get("fees") or 0) for r in rows)
    return (f"{mode}: {len(rows)} closed, ${sum(net):+,.2f} net (after funding ${fund:+,.2f}, fees ${fees:+,.2f}), "
            f"{sum(n > 0 for n in net)}/{len(rows)} won, best ${max(net):+.0f}, worst ${min(net):+.0f}")


def trade_costs(t):
    """(funding, fees) so far on an open trade, signed as P&L. Live: Aster's income history (re-read every
    COSTS_S). Paper: funding tracked at each print, the entry fee."""
    if t["mode"] == "paper":
        return t.get("funding", 0.0), -PAPER_FEE * t.get("notional", 0.0)
    return t.get("funding", 0.0), t.get("fees", 0.0)


def trade_pnl(t):
    """(unrealised $ on the part still held, $ banked by take-profits so far), price only (before fees/funding),
    at the last mark the trader saw."""
    e = t.get("entry")
    if not e:
        return 0.0, 0.0
    last = t.get("last") or e
    if t["mode"] == "paper":
        return t["left"] * t["notional"] * (last / e - 1), t.get("realised", 0.0)
    qty = float(t["qty"])
    banked = sum(lg["frac"] * qty * (lg["px"] - e) for lg in t["legs"][:-1] if lg.get("filled") and lg.get("px"))
    rem = float(t["rem_qty"]) if t.get("rem_qty") is not None else qty
    return rem * (last - e), banked


def report(datadir):
    cfg = load_settings(datadir)
    st = _read_json(Path(datadir) / "wake_live.json", {})
    now = time.time() * 1000
    net, peak = live_drawdown(datadir, st.get("brake_from_ms", 0))
    dd = peak - net
    lines = [f"<b>Wake live</b> — liquid wake-watch signals on Aster: half off +30% (then stop at entry), rest +100%; out at 24h if never +10%, else 72h; stop -30%, trailing 35% under the high",
             f"entries {'ON' if cfg['enabled'] else 'OFF'} · new trades <b>{cfg['mode'].upper()}</b> · "
             f"${float(cfg['size']):.0f} at {int(cfg['lev'])}x isolated"
             + (f" (by volatility: quiet third skipped, x1, x1.5)" if cfg.get("vol_sizing", True) else "") + f" · max {int(cfg['max_open'])} open · "
             f"brake ${float(cfg['halt_loss']):.0f} below peak (now ${dd:.0f} below)" + (f" · <b>BRAKE ON since {st['halted']}</b>" if st.get("halted") else "")]
    trades = (st.get("trades") or {})
    tot = {"live": [0.0, 0.0, 0, 0.0, 0.0], "paper": [0.0, 0.0, 0, 0.0, 0.0]}
    for sym, t in sorted(trades.items(), key=lambda kv: kv[1]["opened_ms"]):
        e = t.get("entry")
        if not e:
            lines.append(f"• {sym} [{t['mode']}] {t.get('status', '?')}")
            continue
        last = t.get("last") or e
        hit = [f"+{lg['lv']:.0%}" for lg in t.get("legs", []) if lg.get("hit") or lg.get("filled")]
        upnl, banked = trade_pnl(t)
        agg = tot[t["mode"]]
        agg[0] += upnl
        agg[1] += banked
        agg[2] += 1
        fund, fees = trade_costs(t)
        agg[3] += fund
        agg[4] += fees
        net = upnl + banked + fund + fees
        lines.append(f"• {sym} [{t['mode']}] {(now - t['opened_ms']) / HOUR_MS:.0f}h in, {e:.6g} → {last:.6g} "
                     f"({last / e - 1:+.0%}) · uPnL <b>${upnl:+.2f}</b>"
                     + (f" · took {', '.join(hit)} (${banked:+.2f} banked)" if hit else "")
                     + (f" · stop {t['stop']['px']:.6g} ({t['stop'].get('kind') or 'stop at entry after +30%'})" if t.get("trail_rule") and (t.get("stop") or {}).get("oid")
                        else " · stop at entry" if (t.get("stop") or {}).get("oid") or t.get("stop_armed") else "")
                     + f" · funding ${fund:+.2f}, fees ${fees:+.2f} → net <b>${net:+.2f}</b>")
    if not trades:
        lines.append("no open trades")
    for mode, (u, b, n, fu, fe) in tot.items():
        if n:
            lines.append(f"<b>{mode} open: ${u + b + fu + fe:+,.2f} net</b> on {n} open = unrealised ${u:+,.2f}"
                         + (f" + banked ${b:+,.2f}" if b else "") + f" + funding ${fu:+,.2f} + fees ${fe:+,.2f}")
    if st.get("foreign"):
        lines.append(f"<i>positions on the Aster account not opened by this trader (never traded): "
                     f"{', '.join(st['foreign'])}</i>")
    lines += [totals_line(datadir, "live"), totals_line(datadir, "paper")]
    return "\n".join(lines)


WL_HELP = ("/wl — status · /wl on|off — entries · /wl paper|live — mode for NEW trades · /wl size 100 · "
           "/wl lev 2 · /wl max 10 · /wl brake 250 · /wl volsize on|off · /wl close SYM · /wl closeall · /wl resume")


def command(datadir, args):
    """/wl subcommands (telegram_monitor.py). Returns the reply."""
    if not args or args[0] in ("status", "s"):
        return report(datadir)
    a = args[0]
    if a in ("on", "off"):
        save_settings(datadir, enabled=a == "on")
        return f"wake live entries {a.upper()}"
    if a in ("paper", "live"):
        cfg = save_settings(datadir, mode=a)
        extra = (f"\n<i>REAL ORDERS from the next liquid signal: ${float(cfg['size']):.0f} at {int(cfg['lev'])}x. "
                 f"Open paper trades stay paper.</i>" if a == "live" else "")
        return f"new wake trades will be <b>{a.upper()}</b>{extra}"
    num = {"size": ("size", float, 10, 2000), "lev": ("lev", int, 1, 5), "max": ("max_open", int, 1, 30),
           "brake": ("halt_loss", float, 10, 5000)}
    if a in num and len(args) > 1:
        key, typ, lo, hi = num[a]
        try:
            v = typ(args[1])
        except ValueError:
            return f"usage: /wl {a} N"
        if not lo <= v <= hi:
            return f"{a} must be between {lo} and {hi}"
        save_settings(datadir, **{key: v})
        return f"wake live {a} set to {v} (new trades)"
    if a == "volsize" and len(args) > 1 and args[1] in ("on", "off"):
        save_settings(datadir, vol_sizing=args[1] == "on")
        return (f"volatility sizing {args[1].upper()} (new trades): "
                + ("by the coin's 24h range: quietest third skipped, middle 1x, top third 1.5x of size" if args[1] == "on" else "every trade at size"))
    if a == "close" and len(args) > 1:
        sym = args[1].upper()
        sym = sym if sym.endswith("USDT") else sym + "USDT"
        add_request(datadir, "close", sym)
        return f"closing {sym} at market within ~30s"
    if a in ("closeall", "resume"):
        add_request(datadir, a)
        return "closing every wake trade at market within ~30s" if a == "closeall" else "clearing the brake"
    return WL_HELP


# ---------------------------------------------------------------- main
def probe(tr):
    ax = tr.ax
    print("signer:", ax.signer or "(none)")
    print("tradable symbols:", len(ax.specs()))
    if not ax.can_trade:
        print("no WAKE_ASTER_SIGNER / WAKE_ASTER_KEY: paper only")
        return
    print(f"USDT available: {ax.available():.2f}")
    pos = ax.positions()
    print("open positions:", {k: str(v) for k, v in pos.items()} or "none")
    if pos:
        print("WARNING: this account already holds positions. Use a separate Aster account from the basis bot.")
    print("open orders:", len(ax.open_orders()))


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--datadir", default="./wakelive")
    p.add_argument("--wake-dir", default=WAKE_DIR)
    p.add_argument("--probe", action="store_true")
    a = p.parse_args()
    tr = Trader(a.datadir, a.wake_dir)
    if a.probe:
        probe(tr)
        return
    cfg = load_settings(a.datadir)
    print(f"wake live up | mode {cfg['mode']} | key {'yes' if tr.ax.can_trade else 'no'} | {tr.dir}", flush=True)
    st = tr.load()
    tr.save(st)
    fails = 0
    while True:
        try:
            tr.step()
            fails = 0
        except Exception as e:                       # keep running; say so if it persists
            fails += 1
            print(f"step failed: {e!r}", flush=True)
            if fails in (3, 30):
                tg.send(f"⚠️ wake live: {fails} passes in a row failed — {e}")
        time.sleep(LOOP_S)


if __name__ == "__main__":
    main()
