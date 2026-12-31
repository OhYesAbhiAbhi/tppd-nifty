"""Offline tests for oi_shadow.py (no Kite, no keys, no network). The key check: it never places an order."""
import os
import tempfile
import unittest
from datetime import date, datetime

import tppd as T
import oi_shadow as O

IST = T.IST


def clock(d, h, m):
    return datetime(d.year, d.month, d.day, h, m, tzinfo=IST)


class NoOrderKite:
    """Instruments, LTP, quotes with OI and 1-min history; any order call fails the test."""

    def __init__(self):
        self.px, self.oi, self.oi_open, self.spot = {}, {}, {}, 26000.0
        self.inst = []
        tok = 1000
        for e in (date(2026, 12, 22), date(2026, 12, 29)):
            for k in range(24500, 27550, 50):
                for t in ("CE", "PE"):
                    tok += 1
                    self.inst.append(dict(name="NIFTY", tradingsymbol=f"N{e:%m%d}{k}{t}", expiry=e, strike=float(k),
                                          instrument_type=t, lot_size=65, exchange="NFO", instrument_token=tok))
        self.by_tok = {i["instrument_token"]: i["tradingsymbol"] for i in self.inst}

    def instruments(self, exch):
        return self.inst if exch == "NFO" else []

    def ltp(self, keys):
        return {k: {"last_price": self.spot if k == "NSE:NIFTY 50" else self.px.get(k, 50.0)} for k in keys}

    def quote(self, keys):
        return {k: {"last_price": self.px.get(k, 50.0), "oi": self.oi.get(k, 0)} for k in keys}

    def historical_data(self, token, a, b, interval, oi=False):
        return [{"date": a, "oi": self.oi_open.get("NFO:" + self.by_tok[token], 0)}]

    def place_order(self, **k):
        raise AssertionError("the shadow must never place an order")

    modify_order = cancel_order = place_order


class ShadowTest(unittest.TestCase):
    def setUp(self):
        self.saved = (T.BASE, T.telegram, O.log)
        T.BASE = tempfile.mkdtemp()
        self.msgs = []
        T.telegram = lambda cfg, name, text: self.msgs.append(text)
        O.log = lambda msg: None
        self.k = NoOrderKite(); self.mkt = T.Market(self.k); self.cfg = {}
        self.saved_now = T.now
        T.now = lambda: datetime(2026, 12, 15, 15, 0, tzinfo=T.IST)    # fixed clock: the fake expiries must not be in the past

    def tearDown(self):
        T.BASE, T.telegram, O.log = self.saved; T.now = self.saved_now

    def set_oi(self, e, atm, ce_now, ce_open, pe_now, pe_open):
        for k in range(atm, atm + 300, 50):
            s = f"NFO:N{e:%m%d}{k}CE"; self.k.oi[s] = ce_now; self.k.oi_open[s] = ce_open
        for k in range(atm - 250, atm + 50, 50):
            s = f"NFO:N{e:%m%d}{k}PE"; self.k.oi[s] = pe_now; self.k.oi_open[s] = pe_open

    def test_decide(self):
        s = O.settings({})
        self.assertEqual(O.decide(0.62, 0.80, s, 0.70), {"level": "CE", "change": "CE", "change150": "CE", "agree": "CE"})
        self.assertEqual(O.decide(0.50, 0.30, s, 0.50), {"level": None, "change": "PE", "change150": None, "agree": None})
        self.assertEqual(O.decide(0.42, 0.35, s), {"level": None, "change": "PE", "change150": None, "agree": "PE"})
        self.assertEqual(O.decide(0.56, None, s), {"level": None, "change": None, "change150": None, "agree": None})

    def test_change_share_signs(self):
        self.assertAlmostEqual(O.change_share([300], [100], [200], [100]), 200 / 300)   # both written, calls more
        self.assertEqual(O.change_share([100], [100], [100], [100]), None)            # nothing changed
        self.assertEqual(O.change_share([50], [100], [150], [100]), -0.5)             # calls cut, puts added: bullish
        self.assertEqual(O.change_share([100], [100], [50], [100]), 0.0)              # only puts cut: not bearish

    def test_entry_morning_exit_and_no_orders(self):
        tue = date(2026, 12, 15); e = date(2026, 12, 22)
        self.k.spot = 26010.0
        self.set_oi(e, 26000, ce_now=300, ce_open=100, pe_now=200, pe_open=150)   # level 0.6, change 0.8 -> all CE
        self.k.px[f"NFO:N{e:%m%d}26100CE"] = 120.0; self.k.px[f"NFO:N{e:%m%d}27000CE"] = 5.0
        st = {}
        self.assertFalse(O.step(self.mkt, self.cfg, st, clock(tue, 14, 59)))       # before 15:00: nothing
        O.step(self.mkt, self.cfg, st, clock(tue, 15, 0))
        for v in O.VARIANTS:
            self.assertEqual(st[v]["typ"], "CE"); self.assertEqual(st[v]["legs"]["short"]["entry"], 120.0)
        O.step(self.mkt, self.cfg, st, clock(tue, 15, 5))                          # no second entry the same day
        self.assertEqual(sum(1 for m in self.msgs if "paper CE spread" in m), 4)
        wed = date(2026, 12, 16)
        self.k.spot = 26150.0                                                      # +0.54% against a short call
        self.k.px[f"NFO:N{e:%m%d}26100CE"] = 190.0; self.k.px[f"NFO:N{e:%m%d}27000CE"] = 8.0
        O.step(self.mkt, self.cfg, st, clock(wed, 9, 19))                          # nothing before 09:20
        self.assertEqual(st["level"]["status"], "open")
        O.step(self.mkt, self.cfg, st, clock(wed, 9, 20))
        self.assertEqual(st["level"]["status"], "closed")
        self.assertEqual(st["level"]["legs"]["short"]["exit"], 190.0)
        self.assertLess(st["level"]["net"], 0)
        with open(os.path.join(T.BASE, O.JOURNAL)) as f:
            rows = f.read().strip().splitlines()
        self.assertEqual(len(rows), 5)                                             # header + 4 versions

    def test_hold_then_expiry_settles_at_intrinsic(self):
        mon = date(2026, 12, 21); e = date(2026, 12, 22)
        self.k.spot = 26000.0
        self.set_oi(e, 26000, ce_now=100, ce_open=100, pe_now=300, pe_open=100)   # level 0.25, change 0.0 -> PE
        self.k.px[f"NFO:N{e:%m%d}25900PE"] = 80.0; self.k.px[f"NFO:N{e:%m%d}25000PE"] = 3.0
        st = {}
        O.step(self.mkt, self.cfg, st, clock(mon, 15, 0))
        self.assertEqual(st["change"]["typ"], "PE")
        self.k.spot = 26050.0                                                      # in our favour at 09:20
        O.step(self.mkt, self.cfg, st, clock(e, 9, 20))
        self.assertEqual(st["change"]["status"], "open")
        O.step(self.mkt, self.cfg, st, clock(e, 15, 20))                           # expiry: OTM short expires
        self.assertEqual(st["change"]["status"], "closed")
        self.assertEqual(st["change"]["legs"]["short"]["exit"], 0.0)
        self.assertGreater(st["change"]["net"], 0)

    def test_open_position_blocks_new_entry(self):
        fri = date(2026, 12, 18); e = date(2026, 12, 22)
        self.set_oi(e, 26000, ce_now=300, ce_open=100, pe_now=200, pe_open=150)
        st = {"level": {"status": "open", "typ": "PE", "date": "2026-12-16", "expiry": "2026-12-22", "checked": True,
                        "spot": 26000.0, "legs": {}}}
        O.step(self.mkt, self.cfg, st, clock(fri, 15, 0))
        self.assertEqual(st["level"]["typ"], "PE")                                 # old one kept, no new CE
        self.assertEqual(st["change"]["typ"], "CE")


if __name__ == "__main__":
    unittest.main()
