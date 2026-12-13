import json
from decimal import Decimal

import pytest

import wake_live as wl

H = wl.HOUR_MS
T0 = 1_800_000_000_000


class Clock:
    def __init__(self, ms):
        self.ms = ms

    def __call__(self):
        return self.ms / 1000


class FakeAster:
    """Enough of Aster for the trader: marks, one-way positions, trigger orders that fire on the mark."""

    def __init__(self, can_trade=True):
        self.can_trade = can_trade
        self.signer = "0xS" if can_trade else None
        self.marks = {}
        self.pos = {}
        self.orders = {}          # oid -> dict
        self.income_rows = []
        self.avail = 1000.0
        self.n = 0
        self.calls = []
        self.fail_next_order = None
        self.liq = {}

    def specs(self):
        return {s: (Decimal("0.0001"), Decimal("0.1"), Decimal("5")) for s in self.marks}

    def premium(self):
        return {s: (px, 0.0001, T0 + 8 * H) for s, px in self.marks.items()}

    def book(self, sym):
        return self.marks[sym] * 0.999, self.marks[sym]

    def positions(self):
        return {s: q for s, q in self.pos.items() if q != 0}

    def available(self):
        return self.avail

    def open_orders(self):
        return [{"orderId": o["orderId"]} for o in self.orders.values() if o["status"] == "NEW"]

    def setup(self, sym, lev):
        self.calls.append(("setup", sym, lev))

    def order(self, **p):
        self.calls.append(("order", p))
        if self.fail_next_order:
            e, self.fail_next_order = self.fail_next_order, None
            raise e
        self.n += 1
        oid = str(self.n)
        sym = p["symbol"]
        if p["type"] == "MARKET":
            q = Decimal(p["quantity"])
            self.pos[sym] = self.pos.get(sym, Decimal(0)) + (q if p["side"] == "BUY" else -q)
            o = {"orderId": oid, "status": "FILLED", "executedQty": p["quantity"], "avgPrice": str(self.marks[sym]),
                 "clientOrderId": p.get("newClientOrderId"), "type": "MARKET", "symbol": sym}
        else:
            o = {"orderId": oid, "status": "NEW", "executedQty": "0", "avgPrice": "0", **p}
        self.orders[oid] = o
        return o

    def get_order(self, sym, oid=None, cid=None):
        if oid:
            return self.orders.get(oid)
        return next((o for o in self.orders.values() if o.get("clientOrderId") == cid), None)

    def cancel(self, sym, oid):
        self.calls.append(("cancel", oid))
        o = self.orders[oid]
        if o["status"] != "NEW":
            raise wl.AsterError("Unknown order sent.", code=-2011)
        o["status"] = "CANCELED"

    def force_orders(self, sym, start_ms):
        return getattr(self, "liquidations", {}).get(sym, [])

    def cancel_all(self, sym):
        for o in self.orders.values():
            if o.get("symbol") == sym and o["status"] == "NEW":
                o["status"] = "CANCELED"

    def income(self, sym, a, b):
        return self.income_rows

    def klines(self, sym, interval, start_ms=None, end_ms=None, limit=500):
        """1h: 24 bars of the given high/low range (none set: no bars, so base size); 5m: one bar per peak set."""
        if interval == "1h":
            r = self.ranges.get(sym) if hasattr(self, "ranges") else None
            if r is None:
                return []
            return [[end_ms - (25 - i) * H, "1", str(1 + r), "1", "1", "0", end_ms - (24 - i) * H - 1] for i in range(25)]
        pk = getattr(self, "peaks", {}).get(sym)
        return [[start_ms, "1", str(pk), "1", "1", "0", start_ms + 1]] if pk else []

    def tick(self, sym, px):
        """Move the mark and fire any trigger orders it crosses."""
        self.marks[sym] = px
        for o in self.orders.values():
            if o.get("symbol") != sym or o["status"] != "NEW" or "stopPrice" not in o:
                continue
            down = o["type"] == "STOP_MARKET"
            if (px <= float(o["stopPrice"])) if down else (px >= float(o["stopPrice"])):
                left = self.pos.get(sym, Decimal(0))
                q = left if o.get("closePosition") else min(left, Decimal(o["quantity"]))
                if q > 0:
                    self.pos[sym] = left - q
                    o.update(status="FILLED", executedQty=str(q), avgPrice=str(px))
                else:
                    o["status"] = "EXPIRED"


@pytest.fixture
def setup(tmp_path):
    wake = tmp_path / "wake"
    wake.mkdir()
    msgs = []
    ax = FakeAster()
    clock = Clock(T0)
    tr = wl.Trader(tmp_path / "live", wake_dir=wake, aster=ax, notify=msgs.append, clock=clock)

    def signal(sym, mark, ts=None, liquid=True):
        ax.marks.setdefault(sym, mark)
        st = json.loads((wake / "wake_watch.json").read_text()) if (wake / "wake_watch.json").exists() else {"active": {}}
        st["active"][sym] = {"ts": ts or clock.ms, "entry": mark, "liquid": liquid}
        (wake / "wake_watch.json").write_text(json.dumps(st))
    return tr, ax, clock, msgs, signal


def test_paper_half_at_30_rest_at_100(setup):
    tr, ax, clock, msgs, signal = setup
    tr.step()                                   # first start
    signal("AAAUSDT", 1.0)
    tr.step()
    st = tr.load()
    assert st["trades"]["AAAUSDT"]["mode"] == "paper"
    assert ax.calls == []                       # paper places nothing
    ax.marks["AAAUSDT"] = 1.35
    clock.ms += H
    tr.step()
    assert tr.load()["trades"]["AAAUSDT"]["left"] == pytest.approx(0.5)
    ax.marks["AAAUSDT"] = 2.05
    clock.ms += H
    tr.step()
    rows = wl.closed_trades(tr.dir)
    assert len(rows) == 1 and rows[0]["reason"] == "take-profits"
    assert float(rows[0]["price_pnl"]) == pytest.approx(100 * (0.5 * 0.3 + 0.5 * 1.0))
    assert "AAAUSDT" not in tr.load()["trades"]


def test_paper_72h_exit_and_ignores_non_liquid(setup):
    tr, ax, clock, msgs, signal = setup
    tr.step()
    signal("AAAUSDT", 1.0)
    signal("BBBUSDT", 1.0, liquid=False)
    tr.step()
    assert set(tr.load()["trades"]) == {"AAAUSDT"}
    ax.marks["AAAUSDT"] = 0.9
    clock.ms += 72 * H
    tr.step()
    r = wl.closed_trades(tr.dir)[0]
    assert r["reason"] == "72h" and float(r["price_pnl"]) == pytest.approx(-10)


def test_skips_stale_old_and_chased(setup):
    tr, ax, clock, msgs, signal = setup
    signal("OLDUSDT", 1.0, ts=T0 - 5 * H)       # before the trader existed
    tr.step()
    assert tr.load()["trades"] == {}
    clock.ms += 2 * H
    signal("STALEUSDT", 1.0, ts=clock.ms - 60 * 60_000)
    ax.marks["RUNUSDT"] = 1.10
    signal("RUNUSDT", 1.0)
    tr.step()
    assert tr.load()["trades"] == {}
    assert any("min old" in m for m in msgs) and any("above the signal" in m for m in msgs)


def test_max_open_cap(setup):
    tr, ax, clock, msgs, signal = setup
    tr.step()
    wl.save_settings(tr.dir, max_open=2)
    for s in ("A1USDT", "A2USDT", "A3USDT"):
        signal(s, 1.0)
    tr.step()
    assert len(tr.load()["trades"]) == 2 and any("the cap is 2" in m for m in msgs)


def test_live_entry_places_two_triggers_and_tp_closes(setup):
    tr, ax, clock, msgs, signal = setup
    tr.step()
    wl.save_settings(tr.dir, mode="live")
    signal("AAAUSDT", 2.0)
    tr.step()
    t = tr.load()["trades"]["AAAUSDT"]
    assert t["status"] == "open" and t["qty"] == "50.0"           # $100 / 2.0 ask, floored to 0.1
    assert ("setup", "AAAUSDT", 2) in ax.calls
    trig = [o for o in ax.orders.values() if o["type"] == "TAKE_PROFIT_MARKET"]
    assert sorted(o["stopPrice"] for o in trig) == ["2.6", "4.0"]
    half = next(o for o in trig if o["stopPrice"] == "2.6")
    assert half["quantity"] == "25.0" and half["reduceOnly"] == "true"
    assert next(o for o in trig if o["stopPrice"] == "4.0")["closePosition"] == "true"
    ax.tick("AAAUSDT", 2.7)
    clock.ms += H
    tr.step()
    assert any("+30% filled" in m for m in msgs)
    ax.tick("AAAUSDT", 4.1)
    ax.income_rows = [{"incomeType": "REALIZED_PNL", "income": "60"}, {"incomeType": "COMMISSION", "income": "-0.2"},
                      {"incomeType": "FUNDING_FEE", "income": "-1.5"}]
    clock.ms += H
    tr.step()
    r = wl.closed_trades(tr.dir)[0]
    assert r["mode"] == "live" and r["reason"] == "take-profits" and float(r["net"]) == pytest.approx(58.3)


def test_live_72h_cancels_triggers_and_sells(setup):
    tr, ax, clock, msgs, signal = setup
    tr.step()
    wl.save_settings(tr.dir, mode="live")
    signal("AAAUSDT", 1.0)
    tr.step()
    clock.ms += 72 * H
    ax.marks["AAAUSDT"] = 0.8
    tr.step()
    assert tr.load()["trades"]["AAAUSDT"]["status"] == "closing"
    assert ax.pos["AAAUSDT"] == 0
    assert all(o["status"] != "NEW" for o in ax.orders.values())
    sell = [c[1] for c in ax.calls if c[0] == "order" and c[1]["side"] == "SELL" and c[1]["type"] == "MARKET"]
    assert sell and sell[0]["reduceOnly"] == "true"
    ax.income_rows = [{"incomeType": "REALIZED_PNL", "income": "-20"}]
    clock.ms += 60_000
    tr.step()
    r = wl.closed_trades(tr.dir)[0]
    assert r["reason"] == "72h" and float(r["net"]) == -20


def test_live_liquidation_and_brake(setup):
    tr, ax, clock, msgs, signal = setup
    tr.step()
    wl.save_settings(tr.dir, mode="live", halt_loss=40)
    signal("AAAUSDT", 1.0)
    tr.step()
    ax.pos["AAAUSDT"] = Decimal(0)                     # liquidated on the venue
    ax.liquidations = {"AAAUSDT": [{"type": "LIQUIDATION", "clientOrderId": "autoclose-1"}]}
    ax.income_rows = [{"incomeType": "REALIZED_PNL", "income": "-48"}, {"incomeType": "INSURANCE_CLEAR", "income": "-2"}]
    clock.ms += H
    tr.step()
    r = wl.closed_trades(tr.dir)[0]
    assert r["reason"] == "liquidated" and float(r["net"]) == -50
    assert tr.load()["halted"]
    signal("BBBUSDT", 1.0)
    tr.step()
    assert "BBBUSDT" not in tr.load()["trades"] and any("brake on" in m for m in msgs)
    wl.command(tr.dir, ["resume"])
    clock.ms += 60_000
    signal("CCCUSDT", 1.0)
    tr.step()
    assert "CCCUSDT" in tr.load()["trades"]


def test_live_never_trades_a_coin_with_a_foreign_position(setup):
    tr, ax, clock, msgs, signal = setup
    tr.step()
    wl.save_settings(tr.dir, mode="live")
    ax.pos["AAAUSDT"] = Decimal("-50")                 # e.g. the basis bot's short
    signal("AAAUSDT", 1.0)
    tr.step()
    assert tr.load()["trades"] == {} and tr.load()["foreign"] == ["AAAUSDT"]


def test_live_ambiguous_entry_recovered_by_client_id(setup):
    tr, ax, clock, msgs, signal = setup
    tr.step()
    wl.save_settings(tr.dir, mode="live")
    signal("AAAUSDT", 1.0)
    # the order lands but the response is lost
    real = ax.order

    def lost(**p):
        real(**p)
        ax.order = real
        raise wl.AsterError("timeout", ambiguous=True)
    ax.order = lost
    tr.step()
    t = tr.load()["trades"]["AAAUSDT"]
    assert t["status"] == "open" and Decimal(t["qty"]) == ax.pos["AAAUSDT"]


def test_live_without_key_skips(setup):
    tr, ax, clock, msgs, signal = setup
    ax.can_trade = False
    tr.step()
    wl.save_settings(tr.dir, mode="live")
    signal("AAAUSDT", 1.0)
    tr.step()
    assert tr.load()["trades"] == {} and any("no Aster key" in m for m in msgs)


def test_manual_close_and_command_parsing(setup):
    tr, ax, clock, msgs, signal = setup
    tr.step()
    signal("AAAUSDT", 1.0)
    tr.step()
    assert "closing AAAUSDT" in wl.command(tr.dir, ["close", "aaa"])
    clock.ms += 60_000
    tr.step()
    assert wl.closed_trades(tr.dir)[0]["reason"] == "manual"
    assert "between" in wl.command(tr.dir, ["lev", "9"])
    assert "set to 3" in wl.command(tr.dir, ["lev", "3"]) and wl.load_settings(tr.dir)["lev"] == 3
    assert "LIVE" in wl.command(tr.dir, ["live"])
    assert "Wake live" in wl.command(tr.dir, [])
    assert "/wl on|off" in wl.command(tr.dir, ["help"])


def test_sign_shape():
    pytest.importorskip("eth_account")
    ax = wl.Aster("0x" + "11" * 20, "0x" + "22" * 32)
    p = ax._sign({"symbol": "AAAUSDT"})
    assert p["signer"] == "0x" + "11" * 20 and p["signature"].startswith("0x") and len(p["signature"]) == 132
    assert int(ax._sign({})["nonce"]) > int(p["nonce"])


def test_report_shows_unrealised_per_trade_and_total(setup):
    tr, ax, clock, msgs, signal = setup
    tr.step()
    signal("PPPUSDT", 1.0)                          # paper
    tr.step()
    wl.save_settings(tr.dir, mode="live")
    signal("LLLUSDT", 2.0)                          # live, 50 @ 2.0
    tr.step()
    ax.marks["PPPUSDT"] = 1.1                       # paper +10% on $100
    ax.tick("LLLUSDT", 2.7)                         # live: half (25) sold at 2.7, 25 left
    ax.marks["LLLUSDT"] = 2.4
    clock.ms += H
    tr.step()
    tr.step()                                       # the take-profit fill is seen, then marked at 2.4
    rep = wl.report(tr.dir)
    assert "PPPUSDT [paper]" in rep and "uPnL <b>$+10.00</b>" in rep
    assert "LLLUSDT [live]" in rep and "uPnL <b>$+10.00</b>" in rep and "$+17.50 banked" in rep   # 25 x 0.4, 25 x 0.7
    assert "live open: $+27.50 net</b> on 1 open = unrealised $+10.00 + banked $+17.50 + funding $+0.00 + fees $+0.00" in rep
    assert "paper open: $+9.96 net</b>" in rep                   # less the $0.04 entry fee


def test_report_includes_funding_and_fees_on_open_live_trades(setup):
    tr, ax, clock, msgs, signal = setup
    tr.step()
    wl.save_settings(tr.dir, mode="live")
    signal("LLLUSDT", 2.0)                          # live, 50 @ 2.0
    tr.step()
    ax.income_rows = [{"incomeType": "FUNDING_FEE", "income": "-1.25"}, {"incomeType": "COMMISSION", "income": "-0.04"}]
    ax.marks["LLLUSDT"] = 2.2
    clock.ms += H
    tr.step()
    rep = wl.report(tr.dir)
    assert "uPnL <b>$+10.00</b>" in rep and "funding $-1.25, fees $-0.04 → net <b>$+8.71</b>" in rep
    assert "live open: $+8.71 net</b>" in rep



def test_legacy_trade_stop_moves_to_entry_after_the_first_take_profit(setup):
    """Trades opened before the trailing stop (no trail_rule) keep the old rule: no stop until the +30% half."""
    tr, ax, clock, msgs, signal = setup
    tr.step()
    wl.save_settings(tr.dir, mode="live")
    signal("AAAUSDT", 2.0)
    real_trail = tr._trail_stop
    tr._trail_stop = lambda *a: None
    tr.step()
    tr._trail_stop = real_trail
    st = tr.load()
    st["trades"]["AAAUSDT"].pop("trail_rule")
    tr.save(st)
    assert not [o for o in ax.orders.values() if o["type"] == "STOP_MARKET"]
    ax.tick("AAAUSDT", 2.7)                     # +30% half fills
    clock.ms += H
    tr.step()
    stops = [o for o in ax.orders.values() if o["type"] == "STOP_MARKET"]
    assert len(stops) == 1 and stops[0]["stopPrice"] == "2.0" and stops[0]["closePosition"] == "true"
    assert any("stop on the rest moved to entry" in m for m in msgs)
    tr.step()
    assert len([o for o in ax.orders.values() if o["type"] == "STOP_MARKET"]) == 1      # placed once
    assert "stop at entry" in wl.report(tr.dir)
    ax.tick("AAAUSDT", 1.95)                    # back through entry: the stop sells the rest
    ax.income_rows = [{"incomeType": "REALIZED_PNL", "income": "14.0"}, {"incomeType": "COMMISSION", "income": "-0.1"}]
    clock.ms += H
    tr.step()
    tr.step()
    r = wl.closed_trades(tr.dir)[0]
    assert r["reason"] == "stop at entry after +30%" and float(r["net"]) == pytest.approx(13.9)


def test_live_stop_below_the_mark_sells_the_rest_at_market(setup):
    tr, ax, clock, msgs, signal = setup
    tr.step()
    wl.save_settings(tr.dir, mode="live")
    signal("AAAUSDT", 2.0)
    real_trail = tr._trail_stop
    tr._trail_stop = lambda *a: None
    tr.step()
    tr._trail_stop = real_trail
    st = tr.load()
    st["trades"]["AAAUSDT"].pop("trail_rule")
    tr.save(st)
    ax.tick("AAAUSDT", 2.7)
    ax.marks["AAAUSDT"] = 1.9                   # already back under entry when the fill is seen
    real = ax.order

    def order(**p):
        if p["type"] == "STOP_MARKET":
            raise wl.AsterError("Order would immediately trigger.", code=-2021)
        return real(**p)
    ax.order = order
    clock.ms += H
    tr.step()
    assert ax.pos["AAAUSDT"] == 0 and any("sold the rest at market" in m for m in msgs)


def test_paper_stop_at_entry_after_the_first_take_profit(setup):
    tr, ax, clock, msgs, signal = setup
    tr.step()
    signal("AAAUSDT", 1.0)
    tr.step()
    ax.marks["AAAUSDT"] = 1.35
    clock.ms += H
    tr.step()
    ax.marks["AAAUSDT"] = 0.99
    clock.ms += H
    tr.step()
    r = wl.closed_trades(tr.dir)[0]
    assert r["reason"] == "stop at entry after +30%"
    assert float(r["price_pnl"]) == pytest.approx(100 * (0.5 * 0.3 + 0.5 * -0.01))


def test_size_follows_the_coins_24h_range(setup):
    tr, ax, clock, msgs, signal = setup
    tr.step()
    wl.save_settings(tr.dir, mode="live")
    ax.ranges = {"HHHUSDT": 0.20, "LLLUSDT": 0.005, "MMMUSDT": 0.045}
    for s in ("HHHUSDT", "LLLUSDT", "MMMUSDT", "NNNUSDT"):          # NNN: no bars -> base size
        signal(s, 1.0)
    tr.step()
    t = tr.load()["trades"]
    assert t["HHHUSDT"]["notional"] == pytest.approx(150.0) and "LLLUSDT" not in t       # quiet third: skipped
    assert t["MMMUSDT"]["notional"] == pytest.approx(100.0) and t["NNNUSDT"]["notional"] == pytest.approx(100.0)
    assert len(tr.load()["ranges"]) == 3
    assert any("high third, 1.5x" in m for m in msgs)
    assert any("skipped LLLUSDT" in m and "quietest third" in m for m in msgs)


def test_live_no_progress_exit_at_24h(setup):
    tr, ax, clock, msgs, signal = setup
    tr.step()
    wl.save_settings(tr.dir, mode="live")
    signal("AAAUSDT", 1.0)
    signal("BBBUSDT", 1.0)
    tr.step()
    ax.peaks = {"AAAUSDT": 1.06, "BBBUSDT": 1.12}                  # BBB traded +12% at some point
    ax.marks.update(AAAUSDT=0.97, BBBUSDT=0.98)
    clock.ms += 23 * H
    tr.step()
    assert ax.pos["AAAUSDT"] > 0                                    # not yet 24h
    clock.ms += H
    tr.step()
    t = tr.load()["trades"]
    assert t["AAAUSDT"]["status"] == "closing" and ax.pos["AAAUSDT"] == 0
    assert ax.pos["BBBUSDT"] > 0 and t["BBBUSDT"].get("noprog_ok")
    ax.income_rows = [{"incomeType": "REALIZED_PNL", "income": "-3"}]
    clock.ms += 60_000
    tr.step()
    r = wl.closed_trades(tr.dir)[0]
    assert r["symbol"] == "AAAUSDT" and r["reason"].startswith("no progress") and "+6%" in r["reason"]
    clock.ms += 10 * H
    tr.step()
    assert ax.pos["BBBUSDT"] > 0                                    # checked once; holds to its exits


def test_paper_no_progress_exit_at_24h(setup):
    tr, ax, clock, msgs, signal = setup
    tr.step()
    signal("PPPUSDT", 1.0)
    tr.step()
    ax.marks["PPPUSDT"] = 1.05
    clock.ms += H
    tr.step()
    ax.marks["PPPUSDT"] = 0.95
    clock.ms += 24 * H
    tr.step()
    r = wl.closed_trades(tr.dir)[0]
    assert r["reason"].startswith("no progress") and float(r["price_pnl"]) == pytest.approx(-5.0)


def _live_stops(ax):
    return [o for o in ax.orders.values() if o["type"] == "STOP_MARKET" and o["status"] == "NEW"]


def _stop_pxs(ax):
    return [float(o["stopPrice"]) for o in _live_stops(ax)]


def test_stop_level_takes_the_highest_floor():
    assert wl.stop_level(1.0, 1.0) == (pytest.approx(0.70), "stop -30%")
    assert wl.stop_level(1.0, 1.0, liq=0.72)[1] == "stop above liquidation"
    assert wl.stop_level(1.0, 1.0, liq=0.72)[0] == pytest.approx(0.756)
    assert wl.stop_level(1.0, 1.2)[0] == pytest.approx(0.78) and wl.stop_level(1.0, 1.2)[1].startswith("trailing")
    assert wl.stop_level(1.0, 1.3, half_sold=True) == (pytest.approx(1.0), "stop at entry after +30%")
    assert wl.stop_level(1.0, 1.8, half_sold=True)[0] == pytest.approx(1.17)        # trail passes entry above +54%


def test_live_stop_placed_at_entry_and_trails_up_never_down(setup):
    tr, ax, clock, msgs, signal = setup
    tr.step()
    wl.save_settings(tr.dir, mode="live")
    signal("AAAUSDT", 2.0)
    tr.step()
    s = _live_stops(ax)
    assert len(s) == 1 and float(s[0]["stopPrice"]) == 1.4 and s[0]["closePosition"] == "true"   # -30%
    assert any("stop 1.4 (-30%)" in m for m in msgs)
    ax.marks["AAAUSDT"] = 2.15                   # 35% under 2.15 = 1.3975: below the -30% stop, no move
    clock.ms += 60_000
    tr.step()
    assert _stop_pxs(ax) == [1.4]
    ax.marks["AAAUSDT"] = 2.5                    # 35% under 2.5 = 1.625
    clock.ms += 60_000
    tr.step()
    assert _stop_pxs(ax) == [1.625]
    assert any("stop raised to 1.625 (trailing stop" in m for m in msgs)
    ax.marks["AAAUSDT"] = 2.1                    # falls back: the stop stays
    clock.ms += 60_000
    tr.step()
    assert _stop_pxs(ax) == [1.625]
    assert "stop 1.625 (trailing stop" in wl.report(tr.dir)
    ax.tick("AAAUSDT", 1.6)                      # through it: Aster sells everything
    ax.income_rows = [{"incomeType": "REALIZED_PNL", "income": "-18.75"}]
    clock.ms += 60_000
    tr.step()
    tr.step()
    r = wl.closed_trades(tr.dir)[0]
    assert r["reason"].startswith("trailing stop") and float(r["net"]) == pytest.approx(-18.75)
    assert all(o["status"] != "NEW" for o in ax.orders.values())


def test_live_stop_respects_liquidation_and_moves_to_entry_after_half(setup):
    tr, ax, clock, msgs, signal = setup
    tr.step()
    wl.save_settings(tr.dir, mode="live")
    signal("AAAUSDT", 2.0)
    tr.step()
    ax.liq = {"AAAUSDT": 1.5}                    # a coin with a high maintenance margin
    clock.ms += 60_000
    tr.step()
    assert _stop_pxs(ax) == [1.575]
    ax.tick("AAAUSDT", 2.7)                      # +30% half fills
    clock.ms += 60_000
    tr.step()
    tr.step()
    assert _stop_pxs(ax) == [2.0]
    assert any("stop raised to 2" in m and "(stop at entry after +30%)" in m for m in msgs)


def test_live_manual_close_is_labelled(setup):
    tr, ax, clock, msgs, signal = setup
    tr.step()
    wl.save_settings(tr.dir, mode="live")
    signal("AAAUSDT", 1.0)
    tr.step()
    ax.pos["AAAUSDT"] = Decimal(0)               # sold in the Aster app
    clock.ms += H
    tr.step()
    assert wl.closed_trades(tr.dir)[0]["reason"] == "closed by hand on Aster"


def test_paper_trailing_stop(setup):
    tr, ax, clock, msgs, signal = setup
    tr.step()
    signal("PPPUSDT", 1.0)
    tr.step()
    ax.marks["PPPUSDT"] = 1.25
    clock.ms += H
    tr.step()
    ax.marks["PPPUSDT"] = 0.80                   # under 35% below 1.25 = 0.8125
    clock.ms += H
    tr.step()
    r = wl.closed_trades(tr.dir)[0]
    assert r["reason"].startswith("trailing stop") and float(r["price_pnl"]) == pytest.approx(-20.0)


def test_live_drawdown_from_peak_and_resume(tmp_path):
    import csv as _csv
    rows = [("live", 1000, 100), ("paper", 1500, -500), ("live", 2000, -60), ("live", 3000, -30)]
    with open(tmp_path / "wake_live_trades.csv", "w", newline="") as f:
        w = _csv.DictWriter(f, fieldnames=["mode", "closed_ms", "net"])
        w.writeheader()
        for m, t, n in rows:
            w.writerow({"mode": m, "closed_ms": t, "net": n})
    assert wl.live_drawdown(tmp_path) == (10.0, 100.0)            # 90 below the +100 peak; paper ignored
    assert wl.live_drawdown(tmp_path, from_ms=2500) == (10.0, 40.0)  # resumed at net +40: fresh peak
    assert wl.live_drawdown(tmp_path, from_ms=9999) == (10.0, 10.0)  # resumed after the last close
