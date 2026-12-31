"""Offline tests for tppd.py (no Kite, no keys, no network).

Covers the fail-safes Abhineet asked for: nothing happens 09:15-09:20, spikes don't fire stops, wings are bought
first and sold last, Kite positions are checked before a buy-back, plus each strategy's rules."""
import json
import os
import tempfile
import unittest
from datetime import date, datetime, timedelta

import tppd as T

IST = T.IST


def clock(h, m, s=0, d=date(2026, 12, 8)):
    return datetime(d.year, d.month, d.day, h, m, s, tzinfo=IST)


class FakeKite:
    """Enough of KiteConnect for the bot: instruments, ltp/quote, orders that fill at once, positions."""

    def __init__(self, px=None, oi=None, depth=None):
        self.px = dict(px or {}); self.oi = dict(oi or {}); self.depth = depth or {}
        self.orders_placed = []; self.pos = {}; self.fail = set(); self._id = 0; self.history = {}

    def instruments(self, exch):
        out = []
        if exch == "NFO":
            for e in (date(2026, 12, 8), date(2026, 12, 15)):
                for k in range(24000, 27050, 50):
                    for t in ("CE", "PE"):
                        out.append(dict(name="NIFTY", tradingsymbol=f"N{e:%m%d}{k}{t}", expiry=e, strike=float(k),
                                        instrument_type=t, lot_size=65, exchange="NFO"))
            out.append(dict(name="NIFTY", tradingsymbol="NFUT", expiry=date(2026, 12, 29), strike=0.0,
                            instrument_type="FUT", lot_size=65, exchange="NFO"))
        return out

    def ltp(self, keys):
        return {k: {"last_price": self.px.get(k, 100.0)} for k in keys}

    def quote(self, keys):
        out = {}
        for k in keys:
            if k in self.depth:
                seq = self.depth[k]
                bid, ask = seq.pop(0) if len(seq) > 1 else seq[0]
                d = {"buy": [{"price": bid}], "sell": [{"price": ask}]}
            else:
                d = {}
            out[k] = {"last_price": self.px.get(k, 100.0), "oi": self.oi.get(k, 0), "depth": d,
                      "ohlc": {"close": self.px.get(k, 100.0)}}
        return out

    def place_order(self, **o):
        if o["tradingsymbol"] in self.fail:
            raise RuntimeError("rejected")
        self._id += 1; oid = str(self._id)
        self.orders_placed.append((o["transaction_type"], o["tradingsymbol"]))
        q = o["quantity"] * (1 if o["transaction_type"] == "BUY" else -1)
        self.pos[o["tradingsymbol"]] = self.pos.get(o["tradingsymbol"], 0) + q
        self.history[oid] = [{"status": "COMPLETE", "average_price": o["price"], "order_id": oid}]
        return oid

    def order_history(self, oid):
        return self.history[oid]

    def orders(self):
        return []

    def positions(self):
        return {"net": [{"tradingsymbol": s, "exchange": "NFO", "product": "NRML", "quantity": q} for s, q in self.pos.items()]}


class Base(unittest.TestCase):
    def setUp(self):
        self.saved = (T.BASE, T.now, T.telegram, T.log, T.time.sleep)
        T.BASE = tempfile.mkdtemp()
        with open(os.path.join(T.BASE, "config.json"), "w") as f:
            json.dump({"api_key": "x", "tppd": {}}, f)
        self.t = clock(15, 0)
        T.now = lambda: self.t
        self.msgs = []
        T.telegram = lambda c, n, m: self.msgs.append(m)
        T.log = lambda n, m: None
        T.time.sleep = lambda x: None

    def tearDown(self):
        T.BASE, T.now, T.telegram, T.log, T.time.sleep = self.saved

    def s(self, name, **kw):
        s = T.settings({"tppd": {}}, name); s.update(kw); return s


class OpeningWindow(Base):
    def test_no_orders_before_0920(self):
        self.assertFalse(T.orders_allowed(clock(9, 15, 2)))
        self.assertFalse(T.orders_allowed(clock(9, 19, 59)))
        self.assertTrue(T.orders_allowed(clock(9, 20, 0)))

    def test_execute_waits_until_0920(self):
        times = iter([clock(9, 16), clock(9, 18), clock(9, 19, 59), clock(9, 20, 1)] + [clock(9, 20, 2)] * 50)
        T.now = lambda: next(times)
        k = FakeKite({"NFO:X": 50}); m = T.Market(k)
        T.execute(m, "t", self.s("s2"), "NFO", "X", "BUY", 65, 50, False, "tppd_t")
        self.assertEqual(k.orders_placed, [("BUY", "X")])            # placed only once the clock passed 09:20

    def test_premium_stop_ignored_before_0920(self):
        self.t = clock(9, 15, 5)
        k = FakeKite({"NFO:SC": 500}); m = T.Market(k)
        st = {"paper": False, "legs": {"short_ce": dict(symbol="SC", exchange="NFO", side="SELL", qty=65, entry=100, open=True)}}
        T.premium_stops(m, {}, "s2", self.s("s2"), st, 1.3, True)
        self.assertTrue(st["legs"]["short_ce"]["open"]); self.assertEqual(k.orders_placed, [])

    def test_daily_loss_stop_not_checked_before_0920(self):
        ctx = T.Ctx.__new__(T.Ctx); ctx.halted = False; ctx.top = {"daily_loss_stop": 1}
        saved = T.book_pnl_today
        T.book_pnl_today = lambda c: -10 ** 9
        try:
            T.daily_loss_check(ctx, clock(9, 17))
            self.assertFalse(ctx.halted)
        finally:
            T.book_pnl_today = saved


class SpikeConfirm(Base):
    def test_one_bad_print_does_not_stop(self):
        k = FakeKite(depth={"NFO:SC": [(140, 142), (101, 103)]}); m = T.Market(k)
        ok, _ = T.confirmed(m, "NFO", "SC", 130)
        self.assertFalse(ok)

    def test_two_reads_above_stop(self):
        k = FakeKite(depth={"NFO:SC": [(140, 142), (139, 141)]}); m = T.Market(k)
        self.assertTrue(T.confirmed(m, "NFO", "SC", 130)[0])

    def test_unreadable_book_never_holds_a_stop(self):
        class Bad(FakeKite):
            def quote(self, keys): raise RuntimeError("down")
        self.assertTrue(T.confirmed(T.Market(Bad()), "NFO", "SC", 130)[0])

    def test_stop_and_move_to_cost(self):
        self.t = clock(12, 0)
        k = FakeKite({"NFO:SC": 140, "NFO:SP": 80}, depth={"NFO:SC": [(139, 141)]}); m = T.Market(k)
        k.pos = {"SC": -65, "SP": -65}
        st = {"paper": False, "legs": {
            "short_ce": dict(symbol="SC", exchange="NFO", side="SELL", qty=65, entry=100, open=True),
            "short_pe": dict(symbol="SP", exchange="NFO", side="SELL", qty=65, entry=100, open=True)}}
        T.premium_stops(m, {}, "s2", self.s("s2"), st, 1.3, True)
        self.assertFalse(st["legs"]["short_ce"]["open"])
        self.assertEqual(st["legs"]["short_pe"]["stop"], 100)       # other short now stops at its entry


class Exits(Base):
    def fly(self, k):
        k.pos = {"WC": 65, "WP": 65, "SC": -65, "SP": -65}
        return {"paper": False, "legs": {
            "wing_ce": dict(symbol="WC", exchange="NFO", side="BUY", qty=65, entry=5, open=True),
            "wing_pe": dict(symbol="WP", exchange="NFO", side="BUY", qty=65, entry=5, open=True),
            "short_ce": dict(symbol="SC", exchange="NFO", side="SELL", qty=65, entry=100, open=True),
            "short_pe": dict(symbol="SP", exchange="NFO", side="SELL", qty=65, entry=100, open=True)}}

    def test_shorts_closed_before_wings(self):
        self.t = clock(15, 25); k = FakeKite(); m = T.Market(k); st = self.fly(k)
        T.close_all(m, {}, "s2", self.s("s2"), st, "time")
        sides = [s for s, _ in k.orders_placed]
        self.assertEqual(sides, ["BUY", "BUY", "SELL", "SELL"])

    def test_wing_kept_while_its_short_cannot_be_closed(self):
        self.t = clock(15, 25); k = FakeKite(); k.fail = {"SC"}; m = T.Market(k); st = self.fly(k)
        T.close_all(m, {}, "s2", self.s("s2"), st, "time")
        self.assertTrue(st["legs"]["short_ce"]["open"])
        self.assertTrue(st["legs"]["wing_ce"]["open"] or st["legs"]["wing_pe"]["open"])
        self.assertNotIn(("SELL", "WC"), k.orders_placed)
        self.assertNotIn(("SELL", "WP"), k.orders_placed)

    def test_no_double_buy_back_when_kite_is_flat(self):
        self.t = clock(10, 0); k = FakeKite({"NFO:SC": 90}); m = T.Market(k); st = self.fly(k); k.pos["SC"] = 0
        T.close_leg(m, {}, "s2", self.s("s2"), st, "short_ce", "stop")
        self.assertEqual(k.orders_placed, []); self.assertFalse(st["legs"]["short_ce"]["open"])

    def test_entry_buys_wings_first_and_unwinds_on_failure(self):
        self.t = clock(11, 30); k = FakeKite(); k.fail = {"SP"}; m = T.Market(k)
        legs = [dict(key="short_ce", exchange="NFO", symbol="SC", side="SELL", qty=65),
                dict(key="short_pe", exchange="NFO", symbol="SP", side="SELL", qty=65),
                dict(key="wing_ce", exchange="NFO", symbol="WC", side="BUY", qty=65),
                dict(key="wing_pe", exchange="NFO", symbol="WP", side="BUY", qty=65)]
        st = T.open_position(m, {}, "s2", self.s("s2"), legs, {})
        self.assertIsNone(st)
        self.assertEqual(k.orders_placed[:2], [("BUY", "WC"), ("BUY", "WP")])
        self.assertTrue(all(q == 0 for q in k.pos.values()))       # everything that filled was unwound


class Rules(Base):
    def test_call_share_and_bias(self):
        self.assertAlmostEqual(T.call_share([30, 30], [10, 10]), 0.75)
        self.assertIsNone(T.call_share([0], [0]))

    def test_s1_lots(self):
        s = self.s("s1")
        self.assertEqual(T.s1_lots(s, 12.0, 50, False), 1)       # low VIX
        self.assertEqual(T.s1_lots(s, 14.0, 3, False), 1)        # 2nd lot only after 10 live trades
        self.assertEqual(T.s1_lots(s, 14.0, 10, False), 2)
        self.assertEqual(T.s1_lots(s, 18.0, 30, True), 1)        # expectancy downgrade

    def test_s1_morning_direction(self):
        self.assertGreater(T.against_pct("CE", 26000, 26100), 0.30)   # up hurts a short call
        self.assertLess(T.against_pct("PE", 26000, 26100), 0)

    def test_expiry_itm_buffer(self):
        self.assertTrue(T.short_itm("CE", 26100, 26085))            # within 20 pts counts
        self.assertFalse(T.short_itm("CE", 26100, 26000))
        self.assertTrue(T.short_itm("PE", 25900, 25910))

    def test_trading_days(self):
        hol = ["2026-12-25"]
        self.assertEqual(T.next_trading_day(date(2026, 12, 24), hol), date(2026, 12, 28))
        self.assertEqual(T.trading_days_between(date(2026, 12, 7), date(2026, 12, 8), []), 1)
        self.assertEqual(T.trading_days_between(date(2026, 12, 4), date(2026, 12, 8), []), 2)

    def test_vix_rise(self):
        self.assertAlmostEqual(T.vix_rise_yesterday([12.0, 12.6]), 5.0)
        self.assertIsNone(T.vix_rise_yesterday([12.0]))

    def test_gap_cap_estimate_respects_wing(self):
        st = {"status": "open", "spot": 26000, "legs": {
            "short": dict(open=True, side="SELL", typ="CE", strike=26100, entry=80, qty=130),
            "wing": dict(open=True, side="BUY", typ="CE", strike=27000, entry=5, qty=130)}}
        self.assertAlmostEqual(T.gap_loss_5pct(st), (900 - 80) * 130)

    def test_adx_trend(self):
        bars, p = [], 26000.0
        for i in range(120):
            p += 6 if i > 60 else (1 if i % 2 else -1)
            bars.append((p - 2, p + 4, p - 4, p))
        adx, pdi, mdi = T.adx_dmi(bars)
        self.assertGreater(pdi[-1], mdi[-1]); self.assertGreater(adx[-1], 25)
        self.assertLess(adx[60], 25)

    def test_delta_pick(self):
        price, d = T.bs_price_delta(26000, 26300, 2 / 252, 0.12, "CE")
        iv = T.implied_vol(price, 26000, 26300, 2 / 252, "CE")
        self.assertAlmostEqual(iv, 0.12, places=3); self.assertTrue(0 < d < 0.5)


class S1Flow(Base):
    def ctx(self, k):
        with open(os.path.join(T.BASE, "config.json")) as f:
            cfg = json.load(f)
        return T.Ctx(T.Market(k), cfg)

    def test_entry_wing_first_then_morning_exit_on_index(self):
        self.t = clock(15, 0, d=date(2026, 12, 9))                # Wednesday
        e = date(2026, 12, 15)
        px = {"NSE:NIFTY 50": 26010.0, "NSE:INDIA VIX": 14.0}
        oi = {f"NFO:N{e:%m%d}{k}CE": 900 for k in range(26000, 26251, 50)}
        oi.update({f"NFO:N{e:%m%d}{k}PE": 300 for k in range(25750, 26001, 50)})
        k = FakeKite(px, oi); ctx = self.ctx(k)
        for i in range(10):                                         # 10 live trades so far -> 2 lots at VIX 14
            T.finish({}, "s1", {"date": "2026-11-01", "paper": False, "lots": 1, "status": "open",
                                "legs": {"x": dict(symbol="X", side="SELL", qty=65, entry=10, exit=5, open=False)}})
        T.S1(ctx).enter()
        st = T.state("s1")
        self.assertEqual(st["typ"], "CE"); self.assertEqual(st["lots"], 2)
        self.assertEqual(k.orders_placed[0], ("BUY", f"N{e:%m%d}27000CE"))   # wing ATM+1000 first
        self.assertEqual(k.orders_placed[1], ("SELL", f"N{e:%m%d}26100CE"))  # then OTM2 short
        # next morning: a 09:17 spike in the option does nothing; at 09:20 Nifty is 0.5% up -> close, short first
        s1 = T.S1(ctx); ctx.today = date(2026, 12, 10)
        self.t = clock(9, 17, d=ctx.today); k.px["NSE:NIFTY 50"] = 26200.0; k.px[f"NFO:N{e:%m%d}26100CE"] = 400
        s1.step(self.t); self.assertEqual(len(k.orders_placed), 2)
        self.t = clock(9, 20, 1, d=ctx.today); k.px["NSE:NIFTY 50"] = 26140.0
        s1.step(self.t)
        st = T.state("s1")
        self.assertEqual(st["status"], "closed")
        self.assertEqual(k.orders_placed[2:], [("BUY", f"N{e:%m%d}26100CE"), ("SELL", f"N{e:%m%d}27000CE")])

    def _exit_morning(self, enabled=True):
        """Wed 15:00 CE entry, Thu 09:20 index exit; returns (kite, ctx, s1, expiry)."""
        if not enabled:
            with open(os.path.join(T.BASE, "config.json"), "w") as f:
                json.dump({"api_key": "x", "tppd": {"s1": {"reentry": False}}}, f)
        self.t = clock(15, 0, d=date(2026, 12, 9)); e = date(2026, 12, 15)
        px = {"NSE:NIFTY 50": 26010.0, "NSE:INDIA VIX": 14.0}
        oi = {f"NFO:N{e:%m%d}{k}CE": 900 for k in range(24000, 27050, 50)}
        oi.update({f"NFO:N{e:%m%d}{k}PE": 300 for k in range(24000, 27050, 50)})
        k = FakeKite(px, oi); ctx = self.ctx(k); T.S1(ctx).enter()
        ctx.today = date(2026, 12, 10); s1 = T.S1(ctx)
        self.t = clock(9, 20, 1, d=ctx.today); k.px["NSE:NIFTY 50"] = 26140.0; s1.step(self.t)
        self.assertEqual(T.state("s1")["status"], "closed"); self.assertEqual(len(k.orders_placed), 4)
        return k, ctx, s1, e

    def test_reentry_when_signal_returns(self):
        k, ctx, s1, e = self._exit_morning()
        self.t = clock(9, 30, d=ctx.today); s1.step(self.t)
        self.assertEqual(len(k.orders_placed), 4)                   # nothing before 09:45
        self.t = clock(9, 45, 5, d=ctx.today); s1.step(self.t)
        st = T.state("s1")
        self.assertEqual(st["status"], "open"); self.assertTrue(st["reentry"]); self.assertEqual(st["date"], str(ctx.today))
        self.assertEqual(k.orders_placed[4:], [("BUY", f"N{e:%m%d}27000CE"), ("SELL", f"N{e:%m%d}26250CE")])  # new ATM 26150 (fake chain tops out at 27000)
        self.t = clock(11, 0, d=ctx.today); s1.step(self.t)
        self.t = clock(15, 0, 5, d=ctx.today); s1.step(self.t)
        self.assertEqual(len(k.orders_placed), 6)                   # one position at a time: no 15:00 entry, no 2nd re-entry
        self.assertFalse(T.state("s1")["checked"])                  # its own 09:20 check comes the next morning

    def test_no_reentry_if_signal_not_back_or_after_cutoff(self):
        k, ctx, s1, e = self._exit_morning()
        for key in list(k.oi):
            if key.endswith("PE"):
                k.oi[key] = 900                                     # 50/50 -> no signal
        for hm in [(9, 45), (10, 30), (12, 59)]:
            self.t = clock(*hm, d=ctx.today); s1.re_next = None; s1.step(self.t)
        self.assertEqual(len(k.orders_placed), 4)
        for key in list(k.oi):
            if key.endswith("PE"):
                k.oi[key] = 100                                     # signal back, but too late
        self.t = clock(13, 1, d=ctx.today); s1.re_next = None; s1.step(self.t)
        self.assertEqual(len(k.orders_placed), 4)

    def test_reentry_can_be_switched_off(self):
        k, ctx, s1, e = self._exit_morning(enabled=False)
        self.t = clock(10, 0, d=ctx.today); s1.step(self.t)
        self.assertEqual(len(k.orders_placed), 4)

    def test_no_reentry_on_opposite_side(self):
        k, ctx, s1, e = self._exit_morning()
        for key in list(k.oi):
            k.oi[key] = 100 if key.endswith("CE") else 900          # now put-heavy: not the CE signal coming back
        self.t = clock(10, 0, d=ctx.today); s1.step(self.t)
        self.assertEqual(len(k.orders_placed), 4)

    def test_morning_hold_and_expiry_settlement(self):
        e = date(2026, 12, 8)
        st = {"status": "open", "date": "2026-12-04", "paper": True, "expiry": str(e), "spot": 26000, "typ": "PE",
              "checked": False, "lots": 1, "legs": {
                  "wing": dict(symbol="WP", exchange="NFO", side="BUY", qty=65, entry=4, open=True, strike=25000, typ="PE"),
                  "short": dict(symbol="SP", exchange="NFO", side="SELL", qty=65, entry=60, open=True, strike=25900, typ="PE")}}
        T.save_state("s1", st)
        k = FakeKite({"NSE:NIFTY 50": 26050.0}); ctx = self.ctx(k); ctx.today = e; s1 = T.S1(ctx)
        self.t = clock(9, 20, 2, d=e); s1.step(self.t)
        self.assertEqual(T.state("s1")["status"], "open")           # Nifty moved in favour: hold
        self.t = clock(15, 20, 5, d=e); s1.step(self.t)
        st = T.state("s1")
        self.assertEqual(st["status"], "closed")                   # out of the money: both expire, no orders
        self.assertEqual(st["legs"]["short"]["exit"], 0.0); self.assertEqual(st["legs"]["short"]["reason"], "expired")


if __name__ == "__main__":
    unittest.main()
