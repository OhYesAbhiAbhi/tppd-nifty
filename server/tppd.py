#!/usr/bin/env python3
"""TPPD weekly book: every finalised Nifty strategy in one bot (Dec 2026 plan, Rs 3L account).

Strategies (days come from instrument expiry dates, never from weekday names):
  s1   OI-bias overnight credit spread  Mon/Tue/Wed/Fri 15:00 entry, 09:20 index check, hold to expiry
       15:00 call share >= 0.60 -> sell OTM2 CE, <= 0.40 -> sell OTM2 PE; wing ATM +-1000 bought first.
       Lots by India VIX previous close: <= 12.5 -> 1 lot, above -> 2 lots (2nd lot only after 10 live S1 trades).
  s2   Day-before-expiry Nifty straddle  11:30 -> 15:25, wings +-500, stop each short at x1.30, move other to cost
  adx  Expiry-day ADX trend sell        ADX(14, 5-min spot) crosses above 25 (09:30-13:45): sell ATM PE if +DI > -DI,
       ATM CE if -DI > +DI. Exit: Nifty 40 pts against, ADX < 22 on a bar close, or 15:10. Re-entry on a new cross.
  sx   Sensex expiry-day straddle       11:30 -> 15:10, naked, stop x1.40 + move to cost.
       Skips if India VIX rose more than 3.3% yesterday, or if S1 holds a position (margin).
  str  Weekly 0.20-delta strangle (PHASE 2, off by default) 15:15 two sessions before expiry, both legs closed
       when either reaches 2x its entry; otherwise held to expiry.

Learnings built in (see claude.ai project "Nifty Claude Bot"):
  * 09:15-09:20 opening window: NO order of any kind before 09:20:00, no premium stop is evaluated, the book loss
    stop is not evaluated, and the S1 morning decision uses the Nifty INDEX (09:20 reading), never option prices.
    (29 Oct sx_fly double buy, 16 Nov / 23 Nov opening spikes, weekend fly delayed-stop tests.)
  * Premium stops (s2/sx/str) need two book reads ~2 s apart at/above the stop (bid/ask mid), so one bad print
    cannot stop a leg. An unreadable book never holds a stop back.
  * Wings are bought before shorts on entry. On every exit/unwind shorts are closed before wings (2 Nov wing
    rejection). A wing is never sold while its short is open. A failed leg is retried after the rest are closed.
  * Before closing any leg the bot reads what Kite actually holds, so a leg is never bought back twice (29 Oct).
    "Couldn't find that order_id" is retried, then looked up. After every exit a leftover check alerts on Telegram.
  * Entry legs that filled but lost their status are found in Kite and unwound too.
  * NRML LIMIT orders with a buffer, chased, cancelled if unfilled (no order left resting). No stop orders rest overnight.
  * Expiry day: an S1/strangle short that is in the money (or within 20 pts) is bought back at 15:20, then its wing
    sold; out-of-the-money legs are left to expire (no brokerage on worthless legs).
  * Margin gate before every entry (wait up to 7 min, then skip with an alert). IPv4 forced for Kite.
  * State files for every position, so a restart (cron re-runs every 10 min with a lock) resumes monitoring.
  * No next-morning re-entry (BTST v1.1). One S1 position at a time; no S1 entry on its own expiry day.
  * Book rules: daily loss stop -Rs 12k (from 09:20), S1 kill switch (-Rs 40k or 4 losses in a row),
    rolling 3/6-month expectancy check (< 0.4x plan -> S1 back to 1 lot / others paused), combined 5%-gap cap
    for overnight positions (Rs 1.25L: S1 at 2 lots alone is ~Rs 1.1L), STOP pause file, manual skip dates in events.json (shared with extras.py).

Usage (from ~/algo with the bot's venv):
  venv/bin/python tppd.py run                  cron every 10 min Mon-Fri; acts 08:45-15:31 IST; one instance at a time
  venv/bin/python tppd.py check                dry run: today's plan, contracts, call share, lots, margin. No orders.
  venv/bin/python tppd.py status               open positions, book flags, last trades
  venv/bin/python tppd.py resume <name>        clear a kill-switch / expectancy pause for one strategy
  venv/bin/python tppd.py flat <name>          close that strategy's open position now (after 09:20)
  venv/bin/python tppd.py skip YYYY-MM-DD why  no tppd entries on that date (events.json)
Settings: config.json -> "tppd" (see DEFAULTS). "paper": true runs everything without orders.
"""
import csv, json, math, os, socket, sys, time
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

try:  # Kite rejects orders sent over this server's IPv6 address (22 Oct): force IPv4.
    import urllib3.util.connection as _uc
    _uc.allowed_gai_family = lambda: socket.AF_INET
except Exception:
    pass

IST = ZoneInfo("Asia/Kolkata")
BASE = os.path.dirname(os.path.abspath(__file__))
PAUSE_FILES = ["STOP", "PAUSE", "PAUSED", "paused", "pause.flag", "stop.flag"]
TOKEN_FILES = ["access_token.txt", "access_token", ".access_token", "token.txt", "session.json", "kite_session.json"]
NIFTY_TOKEN, VIX_TOKEN = 256265, 264969
NO_ORDERS_BEFORE = "09:20"           # hard rule: nothing is sent to the exchange before 09:20:00
GITHUB_1MIN = "https://raw.githubusercontent.com/technovusin/nifty50-historical-data/{br}/1min/{y}/NIFTY50_1min_{f}.csv"

DEFAULTS = {
    "paper": False, "limit_buffer_pct": 3.0, "margin_wait_min": 7, "daily_loss_stop": 12000,
    "gap_cap": 125000, "holidays": [], "confirm_gap_sec": 2,
    "s1": {"enabled": True, "weekdays": [0, 1, 2, 4], "entry": "15:00", "check": "09:20", "expiry_exit": "15:20",
           "thr": 0.60, "otm_pts": 100, "wing_pts": 1000, "oi_range": 250, "tol_pct": 0.30,
           "vix_low": 12.5, "lots_low": 1, "lots_high": 2, "second_lot_after": 10,
           "kill_dd": 40000, "kill_losses": 4, "plan_year": 100000,
           "reentry": True, "reentry_from": "09:45", "reentry_until": "13:00", "reentry_every_sec": 60},
    "s2": {"enabled": True, "entry": "11:30", "exit": "15:25", "stop_pct": 30, "wing_pts": 500, "lots": 1,
           "move_to_cost": True, "plan_year": 33000},
    "adx": {"enabled": True, "first_bar": "09:30", "last_bar": "13:45", "exit": "15:10", "adx_in": 25,
            "adx_out": 22, "stop_pts": 40, "lots": 1, "strike_offset": 0, "margin_wait_min": 2, "plan_year": 21000},
    "sx": {"enabled": True, "entry": "11:30", "exit": "15:10", "stop_pct": 40, "lots": 1, "move_to_cost": True,
           "vix_rise_skip": 3.3, "only_if_s1_flat": True, "plan_year": 15000},
    "str": {"enabled": False, "entry": "15:15", "delta": 0.20, "stop_mult": 2.0, "lots": 1, "expiry_exit": "15:20",
            "plan_year": 45000},
}
NAMES = ["s1", "s2", "adx", "sx", "str"]
INDEX = {"NIFTY": {"exchange": "NFO", "spot": "NSE:NIFTY 50", "name": "NIFTY", "step": 50},
         "SENSEX": {"exchange": "BFO", "spot": "BSE:SENSEX", "name": "SENSEX", "step": 100}}
VIX_KEY = "NSE:INDIA VIX"


# ------------------------------------------------------------------ basics
def now():
    return datetime.now(IST)


def at(hhmm, sec=0, day=None):
    h, m = map(int, hhmm.split(":"))
    return (day or now()).replace(hour=h, minute=m, second=sec, microsecond=0)


def orders_allowed(t=None):
    """The 09:15-09:20 guard: no order, stop or loss check before 09:20:00."""
    return (t or now()) >= at(NO_ORDERS_BEFORE, day=t or now())


_LOGF = {}


def log(name, msg):
    line = f"{now():%Y-%m-%d %H:%M:%S} [{name}] {msg}"
    print(line, flush=True)
    try:
        p = os.path.join(BASE, f"log_tppd_{now():%Y%m%d}.txt")
        if p not in _LOGF:
            _LOGF[p] = open(p, "a")
        _LOGF[p].write(line + "\n"); _LOGF[p].flush()
    except Exception:
        pass


def read_cfg():
    with open(os.path.join(BASE, "config.json")) as f:
        return json.load(f)


def settings(cfg, name=None):
    user = cfg.get("tppd", {}) or {}
    top = {k: v for k, v in DEFAULTS.items() if not isinstance(v, dict)}
    top.update({k: v for k, v in user.items() if not isinstance(v, dict)})
    if name is None:
        return top
    s = dict(DEFAULTS[name]); s.update(user.get(name, {}) or {})
    for k in ("paper", "limit_buffer_pct", "margin_wait_min", "confirm_gap_sec"):
        s.setdefault(k, top[k])
    s["paper"] = bool(s["paper"])
    return s


def telegram(cfg, name, text):
    tok = cfg.get("telegram_token") or cfg.get("telegram_bot_token")
    chat = cfg.get("telegram_chat_id") or cfg.get("chat_id")
    if not (tok and chat):
        return
    try:
        import requests
        requests.post(f"https://api.telegram.org/bot{tok}/sendMessage",
                      data={"chat_id": chat, "text": f"[tppd {name}] {text}"[:4000]}, timeout=10)
    except Exception as e:
        log(name, f"telegram failed: {e}")


def paused():
    return [p for p in PAUSE_FILES if os.path.exists(os.path.join(BASE, p))]


def tick(x):
    return max(0.05, round(round(x / 0.05) * 0.05, 2))


def jload(fn, default):
    p = os.path.join(BASE, fn)
    try:
        if not os.path.exists(p):
            return default
        with open(p) as f:
            return json.load(f)
    except Exception:
        return default


def jsave(fn, obj):
    p = os.path.join(BASE, fn)
    with open(p + ".tmp", "w") as f:
        json.dump(obj, f, indent=1, default=str)
    os.replace(p + ".tmp", p)


def state(name):
    return jload(f"state_tppd_{name}.json", None)


def save_state(name, st):
    jsave(f"state_tppd_{name}.json", st)


def book():
    return jload("tppd_book.json", {"paused": {}, "downgrade": {}})


def save_book(b):
    jsave("tppd_book.json", b)


def charges(sell_value, buy_value, n_orders):
    """Approximate Zerodha F&O option charges (same model as notify.py)."""
    brk = 20.0 * n_orders; txn = 0.0003503 * (sell_value + buy_value); sebi = 0.000001 * (sell_value + buy_value)
    return round(brk + 0.001 * sell_value + txn + sebi + 0.00003 * buy_value + 0.18 * (brk + txn + sebi), 2)


# ------------------------------------------------------------------ calendar
def is_trading_day(d, holidays):
    return d.weekday() < 5 and str(d) not in set(holidays)


def next_trading_day(d, holidays):
    d = d + timedelta(days=1)
    while not is_trading_day(d, holidays):
        d += timedelta(days=1)
    return d


def trading_days_between(a, b, holidays):
    """Trading days after a up to and including b (0 when b == a)."""
    n, d = 0, a
    while d < b:
        d = next_trading_day(d, holidays); n += 1
    return n


# ------------------------------------------------------------------ Kite access
def find_token(cfg):
    for k in ("access_token", "kite_access_token"):
        if cfg.get(k):
            return cfg[k]
    for fn in TOKEN_FILES:
        p = os.path.join(BASE, fn)
        if os.path.exists(p):
            raw = open(p).read().strip()
            if raw.startswith("{"):
                try:
                    j = json.loads(raw); t = j.get("access_token") or j.get("token")
                    if t:
                        return t
                except Exception:
                    pass
            elif raw:
                return raw.split()[0]
    return None


def kite_login(cfg):
    from kiteconnect import KiteConnect
    api_key = cfg.get("api_key") or cfg.get("kite_api_key"); token = find_token(cfg)
    if not api_key or not token:
        raise SystemExit("api_key / access_token not found")
    k = KiteConnect(api_key=api_key); k.set_access_token(token)
    return k


def login_retry(until_hhmm, why):
    last = None
    while True:
        cfg = read_cfg()
        try:
            k = kite_login(cfg); k.profile(); return k
        except SystemExit:
            raise
        except Exception as e:
            if now() >= at(until_hhmm):
                raise RuntimeError(f"login still failing at {until_hhmm}: {e}")
            if last is None or (now() - last).total_seconds() > 120:
                log("login", f"not ready ({e}) - retrying")
                telegram(cfg, "login", f"⚠️ {why}: Zerodha login needed now (phone page → Log in)")
                last = now()
            time.sleep(20)


class Market:
    """Thin cache over Kite: instruments once a day per exchange, quotes with retries."""

    def __init__(self, kite):
        self.k = kite; self._inst = {}

    def instruments(self, index):
        ix = INDEX[index]
        if index not in self._inst:
            self._inst[index] = [i for i in self.k.instruments(ix["exchange"])
                                 if i.get("name") == ix["name"] and i.get("instrument_type") in ("CE", "PE", "FUT")]
        return self._inst[index]

    def expiries(self, index, kind=("CE", "PE")):
        today = now().date()
        return sorted({i["expiry"] for i in self.instruments(index) if i["instrument_type"] in kind and i["expiry"] >= today})

    def option(self, index, expiry, strike, typ):
        return next((i for i in self.instruments(index) if i["expiry"] == expiry and float(i["strike"]) == float(strike)
                     and i["instrument_type"] == typ), None)

    def strikes(self, index, expiry):
        return sorted({float(i["strike"]) for i in self.instruments(index) if i["expiry"] == expiry
                       and i["instrument_type"] in ("CE", "PE")})

    def atm(self, index, expiry, spot):
        return min(self.strikes(index, expiry), key=lambda x: abs(x - spot))

    def quote(self, keys):
        err = None
        for _ in range(3):
            try:
                return self.k.quote(keys)
            except Exception as e:
                err = e; time.sleep(1)
        raise RuntimeError(f"quote failed: {err}")

    def ltp(self, keys):
        err = None
        for _ in range(3):
            try:
                q = self.k.ltp(keys); return {k: float(q[k]["last_price"]) for k in keys}
            except Exception as e:
                err = e; time.sleep(1)
        raise RuntimeError(f"ltp failed: {err}")

    def spot(self, index="NIFTY"):
        k = INDEX[index]["spot"]; return self.ltp([k])[k]


# ------------------------------------------------------------------ orders (v11/v12 safety)
class OrderUnknown(RuntimeError):
    pass


def order_last(kite, oid, tries=8):
    err = None
    for _ in range(tries):
        try:
            h = kite.order_history(oid)
            if h:
                return h[-1]
        except Exception as e:
            err = e
        time.sleep(0.4)
    try:
        for o in kite.orders():
            if str(o.get("order_id")) == str(oid):
                return o
    except Exception as e:
        err = e
    raise OrderUnknown(f"order {oid} status unknown: {err}")


def net_qty(kite, exch, sym):
    for _ in range(3):
        try:
            return sum(int(p.get("quantity") or 0) for p in kite.positions()["net"]
                       if p.get("tradingsymbol") == sym and p.get("exchange") == exch and p.get("product") == "NRML")
        except Exception:
            time.sleep(1)
    return None


def last_fill(kite, sym, side):
    try:
        done = [o for o in kite.orders() if o.get("tradingsymbol") == sym and o.get("transaction_type") == side
                and o.get("status") == "COMPLETE"]
    except Exception:
        return None
    if not done:
        return None
    o = max(done, key=lambda o: str(o.get("order_timestamp") or o.get("exchange_timestamp") or ""))
    return float(o.get("average_price") or 0) or None


def leg_is_flat(held, leg_side):
    if held is None:
        return False
    return held == 0 or (held > 0) == (leg_side == "SELL")


def execute(mkt, name, s, exch, sym, side, qty, ref, paper, tag):
    """LIMIT order with a buffer, chased; never before 09:20; cancelled if still unfilled (nothing left resting)."""
    while not orders_allowed():
        time.sleep(0.5)
    buf = float(s["limit_buffer_pct"]) / 100.0
    if paper:
        log(name, f"PAPER {side} {qty} {sym} @ {ref:.2f}"); return float(ref)
    kite = mkt.k
    price = tick(ref * (1 + buf) if side == "BUY" else ref * (1 - buf))
    oid = kite.place_order(variety="regular", exchange=exch, tradingsymbol=sym, transaction_type=side, quantity=qty,
                           product="NRML", order_type="LIMIT", price=price, validity="DAY", tag=tag[:20])
    log(name, f"order {oid}: {side} {qty} {sym} LIMIT {price}")
    for attempt in range(5):
        for _ in range(10):
            time.sleep(0.5)
            h = order_last(kite, oid)
            if h.get("status") == "COMPLETE":
                avg = float(h.get("average_price") or price); log(name, f"filled {side} {sym} @ {avg}"); return avg
            if h.get("status") in ("REJECTED", "CANCELLED"):
                raise RuntimeError(f"order {oid} {h.get('status')}: {h.get('status_message')}")
        lp = mkt.ltp([f"{exch}:{sym}"])[f"{exch}:{sym}"]
        b2 = buf * (attempt + 2)
        price = tick(lp * (1 + b2) if side == "BUY" else max(0.05, lp * (1 - b2)))
        try:
            kite.modify_order(variety="regular", order_id=oid, price=price); log(name, f"chase {oid} -> {price}")
        except Exception as e:
            log(name, f"modify failed: {e}")
    try:
        kite.cancel_order(variety="regular", order_id=oid); log(name, f"cancelled unfilled {oid}")
        h = order_last(kite, oid)
        if h.get("status") == "COMPLETE":
            return float(h.get("average_price") or price)
    except OrderUnknown:
        raise
    except Exception as e:
        log(name, f"cancel failed: {e}")
    raise RuntimeError(f"order {oid} for {sym} not filled after chasing")


def close_leg(mkt, cfg, name, s, st, k, reason, tries=3):
    """Close one leg. Reads Kite's position first (no double buy-back); retries the order up to `tries` times."""
    L = st["legs"][k]; exch, sym = L["exchange"], L["symbol"]
    side = "BUY" if L["side"] == "SELL" else "SELL"; qty = L["qty"]
    for attempt in range(tries):
        if not st["paper"]:
            held = net_qty(mkt.k, exch, sym)
            if leg_is_flat(held, L["side"]):
                fill = last_fill(mkt.k, sym, side) or mkt.ltp([f"{exch}:{sym}"])[f"{exch}:{sym}"]
                log(name, f"{sym}: Kite shows qty {held} - already closed, recorded @ {fill} (no new order)")
                L.update(open=False, exit=fill, exit_time=str(now()), reason=reason + "/reconciled")
                save_state(name, st); return fill
            if held is not None:
                qty = min(abs(held), L["qty"])
        try:
            p = mkt.ltp([f"{exch}:{sym}"])[f"{exch}:{sym}"]
            fill = execute(mkt, name, s, exch, sym, side, qty, p, st["paper"], f"tppd_{name}")
            L.update(open=False, exit=fill, exit_time=str(now()), reason=reason)
            save_state(name, st); return fill
        except Exception as e:
            log(name, f"close {sym} attempt {attempt + 1} failed: {e}")
            if st["paper"] or attempt == tries - 1:
                raise
            time.sleep(2)


def shorts_first(legs):
    return sorted(legs, key=lambda k: 0 if legs[k]["side"] == "SELL" else 1)


def close_all(mkt, cfg, name, s, st, reason, only=None):
    """Shorts first, then wings; failed legs retried once after the rest; leftover check in Kite afterwards."""
    keys = [k for k in shorts_first(st["legs"]) if st["legs"][k]["open"] and (only is None or k in only)]
    failed = []
    for k in keys:
        L = st["legs"][k]
        if L["side"] == "BUY" and any(o["open"] and o["side"] == "SELL" for o in st["legs"].values()):
            failed.append(k); continue                # never sell a wing while a short is still open
        try:
            close_leg(mkt, cfg, name, s, st, k, reason)
        except Exception as e:
            log(name, f"exit failed {L['symbol']}: {e} - retry after the others"); failed.append(k)
    for k in failed:
        L = st["legs"][k]
        if not L["open"]:
            continue
        if L["side"] == "BUY" and any(o["open"] and o["side"] == "SELL" for o in st["legs"].values()):
            log(name, f"wing {L['symbol']} kept: its short is still open"); continue
        try:
            time.sleep(1); close_leg(mkt, cfg, name, s, st, k, reason)
        except Exception as e:
            log(name, f"EXIT FAILED {L['symbol']}: {e}")
            telegram(cfg, name, f"⚠️ exit failed for {L['symbol']} - close it manually ({e})")
    if not st["paper"]:
        time.sleep(2)
        left = [f"{L['symbol']} qty {h}" for L in st["legs"].values()
                if not L["open"] and (h := net_qty(mkt.k, L["exchange"], L["symbol"]))]
        if left:
            log(name, f"LEFTOVER in Kite: {left}")
            telegram(cfg, name, "⚠️ Kite still shows " + ", ".join(left) + " after the exit - check Positions")


def leg_pnl(L, px=None):
    ex = L.get("exit") if not L["open"] else px
    if ex is None:
        return 0.0
    return ((L["entry"] - ex) if L["side"] == "SELL" else (ex - L["entry"])) * L["qty"]


def finish(cfg, name, st):
    """Write the journal row once every leg is closed."""
    if any(L["open"] for L in st["legs"].values()) or st.get("status") == "closed":
        return
    gross = sum(leg_pnl(L) for L in st["legs"].values())
    sv = sum((L["entry"] if L["side"] == "SELL" else L.get("exit", 0)) * L["qty"] for L in st["legs"].values())
    bv = sum((L["entry"] if L["side"] == "BUY" else L.get("exit", 0)) * L["qty"] for L in st["legs"].values())
    n = sum(1 + (1 if L.get("exit", 0) > 0 and "expired" not in str(L.get("reason")) else 0) for L in st["legs"].values())
    net = gross - charges(sv, bv, n)
    st.update(status="closed", gross=round(gross, 2), net=round(net, 2), closed=str(now())); save_state(name, st)
    p = os.path.join(BASE, "tppd_journal.csv"); new = not os.path.exists(p)
    with open(p, "a", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(["strategy", "entry_date", "exit_date", "paper", "lots", "gross", "net", "legs"])
        w.writerow([name, st["date"], now().date(), st["paper"], st.get("lots", 1), round(gross, 2), round(net, 2),
                    "|".join(f"{k}:{L['symbol']}:{L['entry']}->{L.get('exit')}:{L.get('reason')}" for k, L in st["legs"].items())])
    msg = f"{'PAPER ' if st['paper'] else ''}closed: gross Rs {gross:,.0f}, est. net Rs {net:,.0f}"
    log(name, msg); telegram(cfg, name, msg)


def journal(name=None, live_only=True):
    p = os.path.join(BASE, "tppd_journal.csv")
    if not os.path.exists(p):
        return []
    with open(p) as f:
        rows = list(csv.DictReader(f))
    return [r for r in rows if (name is None or r["strategy"] == name) and (not live_only or r["paper"] == "False")]


def margin_gate(mkt, cfg, name, s, basket_legs, deadline_min=None):
    """Live only: wait until free margin covers the basket (consider_positions), up to margin_wait_min."""
    if s["paper"]:
        return True
    basket = [dict(exchange=x["exchange"], tradingsymbol=x["symbol"], transaction_type=x["side"], variety="regular",
                   product="NRML", order_type="MARKET", quantity=x["qty"], price=0) for x in basket_legs]
    deadline = now() + timedelta(minutes=float(deadline_min if deadline_min is not None else s["margin_wait_min"]))
    told = False
    while True:
        try:
            need = mkt.k.basket_order_margins(basket, consider_positions=True)["final"]["total"]
            m = mkt.k.margins("equity"); avail = m.get("net") or m["available"]["live_balance"]
        except Exception as e:
            log(name, f"margin check failed ({e}) - placing orders anyway"); return True
        if avail >= need * 1.03:
            log(name, f"margin ok: need ~Rs {need:,.0f}, free Rs {avail:,.0f}"); return True
        if now() >= deadline:
            log(name, f"margin short: need ~Rs {need:,.0f}, free Rs {avail:,.0f} - skip")
            telegram(cfg, name, f"skip: margin short (need ~Rs {need:,.0f}, free Rs {avail:,.0f})"); return False
        if not told:
            log(name, f"waiting for margin: need ~Rs {need:,.0f}, free Rs {avail:,.0f}"); told = True
        time.sleep(10)


def open_position(mkt, cfg, name, s, legs, extra):
    """legs: list of dicts {key, exchange, symbol, side, qty}. Wings (BUY) first, then shorts.
    Any failure unwinds what filled (shorts first). Returns the state dict or None."""
    st = dict(extra, status="opening", strategy=name, date=str(now().date()), paper=s["paper"], legs={})
    save_state(name, st)
    px = mkt.ltp([f"{x['exchange']}:{x['symbol']}" for x in legs])
    order = sorted(legs, key=lambda x: 0 if x["side"] == "BUY" else 1)
    done, cur = [], None
    try:
        for x in order:
            cur = x
            fill = execute(mkt, name, s, x["exchange"], x["symbol"], x["side"], x["qty"],
                           px[f"{x['exchange']}:{x['symbol']}"], s["paper"], f"tppd_{name}")
            st["legs"][x["key"]] = dict(symbol=x["symbol"], exchange=x["exchange"], side=x["side"], qty=x["qty"],
                                        entry=fill, open=True, strike=x.get("strike"), typ=x.get("typ"))
            done.append(x["key"]); save_state(name, st)
    except Exception as e:
        if not s["paper"] and cur and cur["key"] not in done:      # did the failed order fill anyway?
            time.sleep(1)
            held = net_qty(mkt.k, cur["exchange"], cur["symbol"])
            if held and (held < 0) == (cur["side"] == "SELL"):
                f2 = last_fill(mkt.k, cur["symbol"], cur["side"]) or px[f"{cur['exchange']}:{cur['symbol']}"]
                st["legs"][cur["key"]] = dict(symbol=cur["symbol"], exchange=cur["exchange"], side=cur["side"],
                                              qty=abs(held), entry=f2, open=True)
                log(name, f"{cur['symbol']} filled despite the error - included in unwind")
        log(name, f"ENTRY FAILED: {e} - unwinding {list(st['legs'])}")
        telegram(cfg, name, f"entry failed ({e}); unwinding {list(st['legs'])}")
        close_all(mkt, cfg, name, s, st, "unwind")
        st["status"] = "failed"; save_state(name, st); return None
    st["status"] = "open"; save_state(name, st)
    credit = sum((L["entry"] if L["side"] == "SELL" else -L["entry"]) * L["qty"] for L in st["legs"].values())
    msg = (f"{'PAPER ' if s['paper'] else ''}entered: "
           + ", ".join(f"{L['side']} {L['symbol']} @ {L['entry']}" for L in st["legs"].values())
           + f" | net credit Rs {credit:,.0f}")
    log(name, msg); telegram(cfg, name, msg)
    return st


# ------------------------------------------------------------------ premium stops with spike confirmation
def book_mid(mkt, exch, sym):
    key = f"{exch}:{sym}"
    q = mkt.quote([key])[key]
    d = q.get("depth") or {}
    bid = next((x["price"] for x in d.get("buy", []) if x.get("price")), 0)
    ask = next((x["price"] for x in d.get("sell", []) if x.get("price")), 0)
    return ((bid + ask) / 2.0, f"bid {bid} ask {ask}") if bid and ask else (float(q["last_price"]), "one-sided book")


def confirmed(mkt, exch, sym, level, gap_sec=2.0, reads=2):
    """True only if `reads` book reads `gap_sec` apart are all at/above level. Unreadable book -> True (never hold a stop)."""
    seen = []
    for i in range(reads):
        if i:
            time.sleep(gap_sec)
        try:
            px, info = book_mid(mkt, exch, sym)
        except Exception as e:
            return True, f"quote failed ({e})"
        seen.append(f"{px:.2f} ({info})")
        if px < level:
            return False, "; ".join(seen)
    return True, "; ".join(seen)


def premium_stops(mkt, cfg, name, s, st, mult, move_to_cost, pair_close=False):
    """One pass over open shorts. Stop = entry x mult (or the cost stop after a move). Never before 09:20.
    pair_close: a confirmed stop on any short closes the whole position (strangle rule)."""
    if not orders_allowed():
        return
    shorts = [k for k, L in st["legs"].items() if L["open"] and L["side"] == "SELL"]
    if not shorts:
        return
    try:
        px = mkt.ltp([f"{st['legs'][k]['exchange']}:{st['legs'][k]['symbol']}" for k in shorts])
    except Exception as e:
        log(name, f"ltp error: {e}"); return
    for k in shorts:
        L = st["legs"][k]
        level = L.get("stop") or L["entry"] * mult
        p = px[f"{L['exchange']}:{L['symbol']}"]
        if p < level:
            continue
        ok, info = confirmed(mkt, L["exchange"], L["symbol"], level, float(s.get("confirm_gap_sec", 2)))
        if not ok:
            log(name, f"spike ignored on {L['symbol']}: ltp {p} >= {level:.2f} but book {info}")
            continue
        why = "cost" if L.get("stop") else "stop"
        log(name, f"{why.upper()} {L['symbol']}: ltp {p} >= {level:.2f}, book {info}")
        if pair_close:
            close_all(mkt, cfg, name, s, st, why); telegram(cfg, name, f"{why} on {L['symbol']} - closed both legs")
            return
        try:
            fill = close_leg(mkt, cfg, name, s, st, k, why)
        except Exception as e:
            if not L.get("alerted"):
                L["alerted"] = True; save_state(name, st)
                telegram(cfg, name, f"⚠️ stop order failed for {L['symbol']} - will retry ({e})")
            continue
        telegram(cfg, name, f"{why} hit on {L['symbol']}: sold {L['entry']}, bought back {fill}")
        if move_to_cost:
            for o, M in st["legs"].items():
                if o != k and M["open"] and M["side"] == "SELL" and not M.get("stop"):
                    M["stop"] = M["entry"]; log(name, f"move to cost: {M['symbol']} stop -> {M['entry']}")
            save_state(name, st)


# ------------------------------------------------------------------ indicators
def rma_series(x, p):
    out, s = [], None
    for v in x:
        if v is None or (isinstance(v, float) and math.isnan(v)):
            out.append(s); continue
        s = v if s is None else (s * (p - 1) + v) / p
        out.append(s)
    return out


def adx_dmi(bars, p=14):
    """Wilder DMI/ADX on bars [(o,h,l,c), ...], identical to the backtest (prep.py). Returns (adx, pdi, mdi) lists."""
    n = len(bars)
    if n < 2:
        return [None] * n, [None] * n, [None] * n
    h = [b[1] for b in bars]; l = [b[2] for b in bars]; c = [b[3] for b in bars]
    tr, pdm, mdm = [float("nan")], [0.0], [0.0]
    for i in range(1, n):
        tr.append(max(h[i] - l[i], abs(h[i] - c[i - 1]), abs(l[i] - c[i - 1])))
        up, dn = h[i] - h[i - 1], l[i - 1] - l[i]
        pdm.append(up if (up > dn and up > 0) else 0.0); mdm.append(dn if (dn > up and dn > 0) else 0.0)
    tr[0] = h[0] - l[0]
    atr = rma_series(tr, p); sp = rma_series(pdm, p); sm = rma_series(mdm, p)
    pdi = [100 * a / b if b else 0.0 for a, b in zip(sp, atr)]
    mdi = [100 * a / b if b else 0.0 for a, b in zip(sm, atr)]
    dx = [100 * abs(a - b) / (a + b) if (a + b) else 0.0 for a, b in zip(pdi, mdi)]
    return rma_series(dx, p), pdi, mdi


def bs_price_delta(S, K, T, v, typ):
    if T <= 0 or v <= 0:
        return max(0.0, (S - K) if typ == "CE" else (K - S)), (1.0 if typ == "CE" and S > K else 0.0)
    d1 = (math.log(S / K) + 0.5 * v * v * T) / (v * math.sqrt(T)); d2 = d1 - v * math.sqrt(T)
    N = lambda z: 0.5 * (1 + math.erf(z / math.sqrt(2)))
    if typ == "CE":
        return S * N(d1) - K * N(d2), N(d1)
    return K * N(-d2) - S * N(-d1), N(d1) - 1


def implied_vol(price, S, K, T, typ):
    lo, hi = 0.01, 3.0
    for _ in range(60):
        m = (lo + hi) / 2
        if bs_price_delta(S, K, T, m, typ)[0] > price:
            hi = m
        else:
            lo = m
    return (lo + hi) / 2


# ------------------------------------------------------------------ 5-minute Nifty bars for ADX
class Bars:
    """History (Kite historical -> local file -> GitHub 1-min data) plus live bars built from spot LTP polls."""
    FILE = "bars5_nifty.csv"

    def __init__(self):
        self.hist = []; self.today = {}; self.closed_upto = None

    def load(self, mkt):
        rows = []
        try:
            c = mkt.k.historical_data(NIFTY_TOKEN, now() - timedelta(days=10), now(), "5minute")
            ist = lambda d: d.astimezone(IST).replace(tzinfo=None) if d.tzinfo else d
            rows = [(ist(x["date"]), x["open"], x["high"], x["low"], x["close"]) for x in c]
            for r in rows:                                  # today's finished bars seed the live dictionary
                if r[0].date() == now().date() and r[0] + timedelta(minutes=5) <= now().replace(tzinfo=None):
                    self.today[r[0]] = r[1:]
            src = "kite historical"
        except Exception as e:
            src = f"local file (kite historical unavailable: {e})"
            rows = self._file()
            if len(rows) < 150:
                rows = sorted(set(rows) | set(self._github()))
                src += " + github"
        self.hist = [r for r in sorted(rows) if r[0].date() < now().date()][-600:]
        log("adx", f"history bars: {len(self.hist)} from {src}")
        return len(self.hist)

    def _file(self):
        p = os.path.join(BASE, self.FILE)
        if not os.path.exists(p):
            return []
        out = []
        with open(p) as f:
            for r in csv.reader(f):
                try:
                    out.append((datetime.fromisoformat(r[0]), *map(float, r[1:5])))
                except Exception:
                    pass
        return out

    def _github(self):
        import requests
        out, d = [], now().date()
        months = [(d.year, d.month), ((d.replace(day=1) - timedelta(days=1)).year, (d.replace(day=1) - timedelta(days=1)).month)]
        for y, m in months:
            for br in ("main", "master"):
                try:
                    r = requests.get(GITHUB_1MIN.format(br=br, y=y, f=f"{y}-{m:02d}"), timeout=20)
                    if r.status_code != 200:
                        continue
                    one = {}
                    for line in r.text.splitlines()[1:]:
                        p = line.split(",")
                        ts = datetime.fromisoformat(p[1]); o, h, l, c = map(float, p[2:6])
                        if not ("09:15" <= ts.strftime("%H:%M") <= "15:29"):
                            continue
                        k = ts.replace(minute=ts.minute - ts.minute % 5, second=0)
                        b = one.get(k)
                        one[k] = (o, h, l, c) if b is None else (b[0], max(b[1], h), min(b[2], l), c)
                    out += [(k, *v) for k, v in one.items()]
                    break
                except Exception as e:
                    log("adx", f"github bars {y}-{m:02d} ({br}) failed: {e}")
        return out

    def add_tick(self, t, px):
        k = t.replace(tzinfo=None, minute=t.minute - t.minute % 5, second=0, microsecond=0)
        if k.strftime("%H:%M") < "09:15" or k.strftime("%H:%M") > "15:25":
            return
        b = self.today.get(k)
        self.today[k] = (px, px, px, px) if b is None else (b[0], max(b[1], px), min(b[2], px), px)

    def closed_bars(self, t):
        """Today's bars whose 5 minutes are over at time t."""
        cut = t.replace(tzinfo=None, second=0, microsecond=0)
        return [(k, *v) for k, v in sorted(self.today.items()) if k + timedelta(minutes=5) <= cut]

    def series(self, t):
        return [r[1:] for r in self.hist] + [r[1:] for r in self.closed_bars(t)]

    def save_today(self):
        p = os.path.join(BASE, self.FILE)
        keep = [r for r in self._file() if r[0] > datetime.now() - timedelta(days=30)]
        have = {r[0] for r in keep}
        keep += [(k, *v) for k, v in sorted(self.today.items()) if k not in have]
        with open(p, "w", newline="") as f:
            csv.writer(f).writerows([(r[0].isoformat(), *r[1:]) for r in sorted(keep)])


# ------------------------------------------------------------------ helpers used by several strategies
def vix_prev_close(mkt):
    try:
        q = mkt.quote([VIX_KEY])[VIX_KEY]; return float((q.get("ohlc") or {}).get("close") or 0) or None
    except Exception:
        return None


def vix_closes(mkt):
    """Last daily India VIX closes before today: Kite historical, else vix_closes.json recorded by this bot."""
    try:
        c = mkt.k.historical_data(VIX_TOKEN, now() - timedelta(days=12), now(), "day")
        return [float(x["close"]) for x in c if x["date"].date() < now().date()]
    except Exception:
        j = jload("vix_closes.json", {})
        return [j[d] for d in sorted(j) if d < str(now().date())]


def vix_rise_yesterday(closes):
    return None if len(closes) < 2 else (closes[-1] / closes[-2] - 1) * 100


def call_share(oi_ce, oi_pe):
    a, b = sum(oi_ce), sum(oi_pe)
    return None if a + b <= 0 else a / (a + b)


def s1_lots(s, vix, live_trades, downgraded):
    if downgraded or vix is None or vix <= s["vix_low"]:
        return int(s["lots_low"])
    if live_trades < int(s["second_lot_after"]):
        return int(s["lots_low"])
    return int(s["lots_high"])


def short_itm(typ, strike, spot, buffer_pts=20):
    """In the money, or within buffer_pts of it, at the expiry-day close-out check."""
    return spot > strike - buffer_pts if typ == "CE" else spot < strike + buffer_pts


def against_pct(typ, entry_spot, spot):
    """% move against a short option: up hurts a short call, down hurts a short put."""
    mv = (spot - entry_spot) / entry_spot * 100
    return mv if typ == "CE" else -mv


def gap_loss_5pct(st):
    """Rough loss on one open overnight position if Nifty gaps 5% the wrong way (for the combined gap cap)."""
    if not st or st.get("status") != "open":
        return 0.0
    shorts = [L for L in st["legs"].values() if L["open"] and L["side"] == "SELL"]
    wings = [L for L in st["legs"].values() if L["open"] and L["side"] == "BUY"]
    spot = float(st.get("spot") or 0)
    loss = 0.0
    for L in shorts:
        move = spot * 0.05
        intrinsic = max(0.0, (spot + move - L["strike"]) if L["typ"] == "CE" else (L["strike"] - (spot - move)))
        w = next((W for W in wings if W["typ"] == L["typ"]), None)
        if w:
            intrinsic = min(intrinsic, abs(w["strike"] - L["strike"]))
        loss = max(loss, (intrinsic - L["entry"]) * L["qty"])
    return max(0.0, loss)


def skip_dates():
    j = jload("events.json", {"events": []})
    ev = j.get("events", []) if isinstance(j, dict) else j
    return {e["date"] for e in ev if e.get("skip") or (e.get("intraday") and e.get("type") in ("budget", "rbi", "manual"))}


# ------------------------------------------------------------------ strategies
class Ctx:
    def __init__(self, mkt, cfg):
        self.mkt, self.cfg = mkt, cfg
        self.top = settings(cfg)
        self.hol = self.top.get("holidays", [])
        self.today = now().date()
        self.book = book()
        self.halted = False                    # daily loss stop hit
        self.marks = {}                        # overnight position value at 09:20 for the daily loss stop

    def allowed(self, name):
        s = settings(self.cfg, name)
        if not s["enabled"]:
            return False, "disabled"
        if paused():
            return False, f"paused {paused()}"
        if self.halted:
            return False, "daily loss stop hit"
        if self.book["paused"].get(name):
            return False, f"paused by book rule: {self.book['paused'][name]}"
        if str(self.today) in skip_dates():
            return False, "skip date (events.json)"
        return True, ""

    def nifty_dte(self):
        e = self.mkt.expiries("NIFTY")[0]
        return trading_days_between(self.today, e, self.hol), e


class S1:
    name = "s1"

    def __init__(self, ctx):
        self.c = ctx; self.s = settings(ctx.cfg, "s1"); self.tried_entry = False
        self.re_next = None; self.re_told = False

    def step(self, t):
        st = state("s1")
        if st and st.get("status") == "open":
            self.morning(t, st); self.expiry(t, st)
        elif self.reentry_due(t, st):
            self.reentry(t, st)
        elif not self.tried_entry and t >= at(self.s["entry"]) and t < at(self.s["entry"]) + timedelta(minutes=10):
            self.tried_entry = True
            if st and st["date"] == str(self.c.today) and st.get("status") in ("closed", "failed", "opening"):
                log("s1", "already entered today - no second entry"); return
            self.enter()

    def morning(self, t, st):
        """Once, at 09:20 on the first session after entry: index-based decision. Nothing at all 09:15-09:20."""
        if st.get("checked") or st["date"] == str(self.c.today) or t < at(self.s["check"]):
            return
        spot = self.c.mkt.spot()
        ag = against_pct(st["typ"], st["spot"], spot)
        st["checked"] = True; st["check_spot"] = spot; save_state("s1", st)
        if t > at(self.s["check"]) + timedelta(minutes=10):
            telegram(self.c.cfg, "s1", f"⚠️ 09:20 check ran late at {t:%H:%M} (bot started late) - used Nifty {spot}")
        if ag > float(self.s["tol_pct"]):
            log("s1", f"09:20 check: Nifty {spot} is {ag:.2f}% against (> {self.s['tol_pct']}%) - closing")
            st["morning_exit"] = str(self.c.today); save_state("s1", st)
            close_all(self.c.mkt, self.c.cfg, "s1", self.s, st, "morning")
            finish(self.c.cfg, "s1", st); self.kill_check()
        else:
            log("s1", f"09:20 check: Nifty {spot}, {ag:+.2f}% against - hold to expiry")
            telegram(self.c.cfg, "s1", f"09:20 check passed ({ag:+.2f}% vs {self.s['tol_pct']}%) - holding to expiry")

    def expiry(self, t, st):
        if st["expiry"] != str(self.c.today) or t < at(self.s["expiry_exit"]):
            return
        settle_expiry(self.c, "s1", self.s, st)
        self.kill_check()

    def kill_check(self):
        rows = journal("s1")
        if not rows:
            return
        eq, peak, dd = 0.0, 0.0, 0.0
        for r in rows:
            eq += float(r["net"]); peak = max(peak, eq); dd = min(dd, eq - peak)
        streak = 0
        for r in reversed(rows):
            if float(r["net"]) < 0:
                streak += 1
            else:
                break
        why = None
        if dd <= -float(self.s["kill_dd"]):
            why = f"drawdown Rs {dd:,.0f}"
        elif streak >= int(self.s["kill_losses"]):
            why = f"{streak} losses in a row"
        if why:
            b = book(); b["paused"]["s1"] = why; save_book(b); self.c.book = b
            telegram(self.c.cfg, "s1", f"⛔ kill switch: {why}. S1 paused - `tppd.py resume s1` to restart")

    def reentry_due(self, t, st):
        """After today's 09:20 exit: watch for the same-side signal to return, reentry_from..reentry_until, once."""
        if not (st and self.s.get("reentry") and st.get("morning_exit") == str(self.c.today) and st.get("status") == "closed"):
            return False
        if st.get("reentry_done") or t < at(self.s["reentry_from"]) or t > at(self.s["reentry_until"]):
            return False
        return self.re_next is None or t >= self.re_next

    def reentry(self, t, st):
        self.re_next = t + timedelta(seconds=float(self.s["reentry_every_sec"]))
        if not self.re_told:
            self.re_told = True
            log("s1", f"watching for re-entry ({st['typ']}, call share back {'>=' if st['typ'] == 'CE' else '<='} "
                      f"{float(self.s['thr']) if st['typ'] == 'CE' else 1 - float(self.s['thr']):.2f}) until {self.s['reentry_until']}")
        ok, why = self.c.allowed("s1")
        if not ok:
            st["reentry_done"] = f"blocked: {why}"; save_state("s1", st)
            log("s1", f"no re-entry: {why}"); return
        cs, e, spot, atm = self.signal()
        if cs is None:
            return
        thr = float(self.s["thr"]); typ = st["typ"]
        if not ((typ == "CE" and cs >= thr) or (typ == "PE" and cs <= 1 - thr)):
            return
        st["reentry_done"] = str(now()); save_state("s1", st)       # once a day, whatever happens next
        log("s1", f"re-entry: call share {cs:.3f} back on the {typ} side at {t:%H:%M} (expiry {e})")
        telegram(self.c.cfg, "s1", f"🔁 re-entry: call share back to {cs:.0%} at {t:%H:%M} - selling {typ} again")
        self.open_spread(typ, cs, e, spot, atm, reentry=True)

    def signal(self):
        mkt = self.c.mkt
        exps = [e for e in mkt.expiries("NIFTY") if e > self.c.today]
        e = exps[0]; spot = mkt.spot(); atm = mkt.atm("NIFTY", e, spot)
        rng = float(self.s["oi_range"])
        ce = [mkt.option("NIFTY", e, k, "CE") for k in mkt.strikes("NIFTY", e) if atm <= k <= atm + rng]
        pe = [mkt.option("NIFTY", e, k, "PE") for k in mkt.strikes("NIFTY", e) if atm - rng <= k <= atm]
        keys = [f"NFO:{i['tradingsymbol']}" for i in ce + pe if i]
        q = mkt.quote(keys)
        oi = lambda lst: [float(q.get(f"NFO:{i['tradingsymbol']}", {}).get("oi") or 0) for i in lst if i]
        return call_share(oi(ce), oi(pe)), e, spot, atm

    def enter(self):
        ok, why = self.c.allowed("s1")
        if not ok:
            log("s1", f"no entry: {why}"); return
        if self.c.today.weekday() not in self.s["weekdays"]:
            log("s1", "not an S1 entry day"); return
        cs, e, spot, atm = self.signal()
        if cs is None:
            log("s1", "call share unavailable - no trade"); return
        thr = float(self.s["thr"])
        typ = "CE" if cs >= thr else ("PE" if cs <= 1 - thr else None)
        log("s1", f"15:00 call share {cs:.3f} (expiry {e}) -> {typ or 'no bias, no trade'}")
        if not typ:
            return
        self.open_spread(typ, cs, e, spot, atm)

    def open_spread(self, typ, cs, e, spot, atm, reentry=False):
        mkt = self.c.mkt; sgn = 1 if typ == "CE" else -1
        short = mkt.option("NIFTY", e, atm + sgn * float(self.s["otm_pts"]), typ)
        wing = mkt.option("NIFTY", e, min(mkt.strikes("NIFTY", e), key=lambda k: abs(k - (atm + sgn * float(self.s["wing_pts"])))), typ)
        if not short or not wing:
            log("s1", "contracts missing - no trade"); return
        vix = vix_prev_close(mkt)
        lots = s1_lots(self.s, vix, len(journal("s1")), self.c.book["downgrade"].get("s1"))
        qty = int(short["lot_size"]) * lots
        new = {"status": "open", "spot": spot, "legs": {
            "short": dict(open=True, side="SELL", typ=typ, strike=float(short["strike"]), entry=0, qty=qty),
            "wing": dict(open=True, side="BUY", typ=typ, strike=float(wing["strike"]), entry=0, qty=qty)}}
        px = mkt.ltp([f"NFO:{short['tradingsymbol']}", f"NFO:{wing['tradingsymbol']}"])
        new["legs"]["short"]["entry"] = px[f"NFO:{short['tradingsymbol']}"]; new["legs"]["wing"]["entry"] = px[f"NFO:{wing['tradingsymbol']}"]
        others = sum(gap_loss_5pct(state(n)) for n in ("str",))
        if others + gap_loss_5pct(new) > float(self.c.top["gap_cap"]):
            log("s1", "combined 5% gap loss above the cap - skip"); telegram(self.c.cfg, "s1", "skip: gap cap"); return
        legs = [dict(key="wing", exchange="NFO", symbol=wing["tradingsymbol"], side="BUY", qty=qty, strike=float(wing["strike"]), typ=typ),
                dict(key="short", exchange="NFO", symbol=short["tradingsymbol"], side="SELL", qty=qty, strike=float(short["strike"]), typ=typ)]
        if not margin_gate(mkt, self.c.cfg, "s1", self.s, legs):
            return
        open_position(mkt, self.c.cfg, "s1", self.s, legs,
                      dict(expiry=str(e), spot=spot, typ=typ, lots=lots, vix=vix, call_share=round(cs, 4), checked=False,
                           reentry=reentry))


def settle_expiry(ctx, name, s, st):
    """Expiry day 15:20: ITM (or within 20 pts) shorts bought back, then their wings sold; OTM legs expire."""
    mkt = ctx.mkt; spot = mkt.spot()
    itm = [k for k, L in st["legs"].items() if L["open"] and L["side"] == "SELL" and short_itm(L["typ"], L["strike"], spot)]
    if itm:
        log(name, f"expiry: Nifty {spot}, closing in-the-money shorts {itm}")
        close_all(mkt, ctx.cfg, name, s, st, "expiry_itm", only=itm)
        for k, W in st["legs"].items():                 # sell a wing only once its own short is closed and it has value
            if W["open"] and W["side"] == "BUY" and not any(L["open"] and L["side"] == "SELL" and L["typ"] == W["typ"] for L in st["legs"].values()):
                val = mkt.ltp([f"{W['exchange']}:{W['symbol']}"])[f"{W['exchange']}:{W['symbol']}"]
                if val >= 1.0:
                    close_all(mkt, ctx.cfg, name, s, st, "expiry_wing", only=[k])
    for L in st["legs"].values():                       # whatever is left expires worthless (out of the money)
        if L["open"]:
            intrinsic = max(0.0, (spot - L["strike"]) if L["typ"] == "CE" else (L["strike"] - spot))
            L.update(open=False, exit=round(intrinsic, 2), exit_time=str(now()), reason="expired")
    save_state(name, st); finish(ctx.cfg, name, st)


class Straddle:
    """s2 (Nifty, day before expiry, wings) and sx (Sensex, expiry day, naked)."""

    def __init__(self, ctx, name):
        self.c, self.name = ctx, name; self.s = settings(ctx.cfg, name); self.tried = False

    def today_ok(self):
        mkt, c = self.c.mkt, self.c
        if self.name == "s2":
            dte, e = c.nifty_dte(); return dte == 1, e, "NIFTY"
        e = mkt.expiries("SENSEX")[0]; return e == c.today, e, "SENSEX"

    def step(self, t):
        st = state(self.name)
        if st and st.get("status") == "open" and st["date"] != str(self.c.today):
            if orders_allowed(t):                     # an intraday position left over from an earlier day: close it
                telegram(self.c.cfg, self.name, "⚠️ position from an earlier day still open - closing it now")
                close_all(self.c.mkt, self.c.cfg, self.name, self.s, st, "stale"); finish(self.c.cfg, self.name, st)
            return
        if st and st.get("status") == "open" and st["date"] == str(self.c.today):
            premium_stops(self.c.mkt, self.c.cfg, self.name, self.s, st, 1 + self.s["stop_pct"] / 100.0, self.s["move_to_cost"])
            if t >= at(self.s["exit"]):
                close_all(self.c.mkt, self.c.cfg, self.name, self.s, st, "time"); finish(self.c.cfg, self.name, st)
            elif not any(L["open"] and L["side"] == "SELL" for L in st["legs"].values()):
                close_all(self.c.mkt, self.c.cfg, self.name, self.s, st, "shorts_done"); finish(self.c.cfg, self.name, st)
        elif not self.tried and at(self.s["entry"]) <= t < at(self.s["entry"]) + timedelta(minutes=5):
            self.tried = True
            if st and st["date"] == str(self.c.today):
                log(self.name, "already traded today - no second entry"); return
            self.enter()

    def enter(self):
        day, e, index = self.today_ok()
        if not day:
            return
        ok, why = self.c.allowed(self.name)
        if not ok:
            log(self.name, f"no entry: {why}"); return
        if self.name == "sx":
            rise = vix_rise_yesterday(vix_closes(self.c.mkt))
            if rise is not None and rise > float(self.s["vix_rise_skip"]):
                log("sx", f"skip: India VIX rose {rise:.1f}% yesterday"); telegram(self.c.cfg, "sx", f"skip: VIX +{rise:.1f}% yesterday"); return
            s1 = state("s1")
            if self.s["only_if_s1_flat"] and s1 and s1.get("status") == "open":
                log("sx", "skip: S1 holds a position (margin)"); return
        mkt = self.c.mkt; ix = INDEX[index]; spot = mkt.spot(index); atm = mkt.atm(index, e, spot)
        ce, pe = mkt.option(index, e, atm, "CE"), mkt.option(index, e, atm, "PE")
        qty = int(ce["lot_size"]) * int(self.s["lots"])
        legs = []
        if self.s.get("wing_pts"):
            ks = mkt.strikes(index, e); w = float(self.s["wing_pts"])
            wc = mkt.option(index, e, min(ks, key=lambda k: abs(k - (atm + w))), "CE")
            wp = mkt.option(index, e, min(ks, key=lambda k: abs(k - (atm - w))), "PE")
            legs += [dict(key="wing_ce", exchange=ix["exchange"], symbol=wc["tradingsymbol"], side="BUY", qty=qty, strike=float(wc["strike"]), typ="CE"),
                     dict(key="wing_pe", exchange=ix["exchange"], symbol=wp["tradingsymbol"], side="BUY", qty=qty, strike=float(wp["strike"]), typ="PE")]
        legs += [dict(key="short_ce", exchange=ix["exchange"], symbol=ce["tradingsymbol"], side="SELL", qty=qty, strike=atm, typ="CE"),
                 dict(key="short_pe", exchange=ix["exchange"], symbol=pe["tradingsymbol"], side="SELL", qty=qty, strike=atm, typ="PE")]
        if not margin_gate(mkt, self.c.cfg, self.name, self.s, legs):
            return
        open_position(mkt, self.c.cfg, self.name, self.s, legs, dict(expiry=str(e), spot=spot, atm=atm, index=index))


class ADX:
    name = "adx"

    def __init__(self, ctx):
        self.c = ctx; self.s = settings(ctx.cfg, "adx"); self.bars = Bars(); self.ready = False
        self.last_bar = None; self.today_is = None; self.exit_bar = None

    def active(self):
        if self.today_is is None:
            dte, e = self.c.nifty_dte(); self.today_is = (dte == 0); self.exp = e
        return self.today_is

    def step(self, t):
        if not self.active() or not settings(self.c.cfg, "adx")["enabled"]:
            return
        if not self.ready:
            self.bars.load(self.c.mkt); self.ready = True
        try:
            spot = self.c.mkt.spot()
        except Exception as e:
            log("adx", f"spot error {e}"); return
        self.bars.add_tick(t, spot)
        st = state("adx")
        if st and st.get("status") == "open" and st["date"] == str(self.c.today):
            ag = (st["spot"] - spot) if st["typ"] == "PE" else (spot - st["spot"])   # index points against
            if orders_allowed(t) and ag >= float(self.s["stop_pts"]):
                log("adx", f"index stop: Nifty {spot}, {ag:.1f} pts against"); self.exit(st, "index_stop"); return
            if t >= at(self.s["exit"]):
                self.exit(st, "time"); return
        closed = self.bars.closed_bars(t)
        if not closed or closed[-1][0] == self.last_bar:
            return
        self.last_bar = closed[-1][0]
        adx, pdi, mdi = adx_dmi(self.bars.series(t), 14)
        if len(adx) < 30 or adx[-1] is None or adx[-2] is None:
            return
        bar_hm = self.last_bar.strftime("%H:%M")
        log("adx", f"bar {bar_hm} close {closed[-1][4]:.1f} ADX {adx[-1]:.1f} +DI {pdi[-1]:.1f} -DI {mdi[-1]:.1f}")
        st = state("adx")
        if st and st.get("status") == "open" and st["date"] == str(self.c.today):
            if adx[-1] < float(self.s["adx_out"]):
                self.exit(st, f"adx<{self.s['adx_out']}")
            return
        if self.exit_bar is not None and self.last_bar <= self.exit_bar:
            return
        if self.s["first_bar"] <= bar_hm <= self.s["last_bar"] and adx[-1] > self.s["adx_in"] >= adx[-2]:
            self.enter("PE" if pdi[-1] > mdi[-1] else "CE", spot)

    def enter(self, typ, spot):
        ok, why = self.c.allowed("adx")
        if not ok:
            log("adx", f"no entry: {why}"); return
        mkt = self.c.mkt; e = self.exp; atm = mkt.atm("NIFTY", e, spot)
        k = atm + (float(self.s["strike_offset"]) * (-1 if typ == "PE" else 1))
        opt = mkt.option("NIFTY", e, k, typ); qty = int(opt["lot_size"]) * int(self.s["lots"])
        legs = [dict(key="short", exchange="NFO", symbol=opt["tradingsymbol"], side="SELL", qty=qty, strike=k, typ=typ)]
        if not margin_gate(mkt, self.c.cfg, "adx", self.s, legs, deadline_min=self.s["margin_wait_min"]):
            return
        open_position(mkt, self.c.cfg, "adx", self.s, legs, dict(expiry=str(e), spot=spot, typ=typ))

    def exit(self, st, why):
        t = now().replace(tzinfo=None, second=0, microsecond=0)
        self.exit_bar = t.replace(minute=t.minute - t.minute % 5)
        close_all(self.c.mkt, self.c.cfg, "adx", self.s, st, why); finish(self.c.cfg, "adx", st)


class Strangle:
    name = "str"

    def __init__(self, ctx):
        self.c = ctx; self.s = settings(ctx.cfg, "str"); self.tried = False

    def step(self, t):
        st = state("str")
        if st and st.get("status") == "open":
            premium_stops(self.c.mkt, self.c.cfg, "str", self.s, st, float(self.s["stop_mult"]), False, pair_close=True)
            st = state("str")
            if st and st.get("status") == "open":
                if not any(L["open"] for L in st["legs"].values()):
                    finish(self.c.cfg, "str", st)
                elif st["expiry"] == str(self.c.today) and t >= at(self.s["expiry_exit"]):
                    settle_expiry(self.c, "str", self.s, st)
        elif self.s["enabled"] and not self.tried and at(self.s["entry"]) <= t < at(self.s["entry"]) + timedelta(minutes=5):
            self.tried = True
            if st and st["date"] == str(self.c.today):
                return
            self.enter()

    def enter(self):
        ok, why = self.c.allowed("str")
        if not ok:
            log("str", f"no entry: {why}"); return
        dte, e = self.c.nifty_dte()
        if dte != 2:
            return
        mkt = self.c.mkt; spot = mkt.spot()
        T = (2 + 0.25) / 252
        best = {}
        for typ in ("CE", "PE"):
            ks = [k for k in mkt.strikes("NIFTY", e) if (k > spot if typ == "CE" else k < spot) and abs(k - spot) <= 1500]
            opts = [mkt.option("NIFTY", e, k, typ) for k in ks]
            px = mkt.ltp([f"NFO:{o['tradingsymbol']}" for o in opts if o])
            for o in opts:
                p = px.get(f"NFO:{o['tradingsymbol']}", 0)
                if p <= 0.5:
                    continue
                d = abs(bs_price_delta(spot, float(o["strike"]), T, implied_vol(p, spot, float(o["strike"]), T, typ), typ)[1])
                if typ not in best or abs(d - self.s["delta"]) < abs(best[typ][1] - self.s["delta"]):
                    best[typ] = (o, d)
        if len(best) < 2:
            log("str", "no 0.20-delta strikes found"); return
        qty = int(best["CE"][0]["lot_size"]) * int(self.s["lots"])
        legs = [dict(key=f"short_{t.lower()}", exchange="NFO", symbol=best[t][0]["tradingsymbol"], side="SELL", qty=qty,
                     strike=float(best[t][0]["strike"]), typ=t) for t in ("CE", "PE")]
        new = {"status": "open", "spot": spot, "legs": {x["key"]: dict(open=True, side="SELL", typ=x["typ"], strike=x["strike"],
               entry=mkt.ltp([f"NFO:{x['symbol']}"])[f"NFO:{x['symbol']}"], qty=qty) for x in legs}}
        if gap_loss_5pct(state("s1")) + gap_loss_5pct(new) > float(self.c.top["gap_cap"]):
            log("str", "combined 5% gap loss above the cap - skip"); return
        if not margin_gate(mkt, self.c.cfg, "str", self.s, legs):
            return
        open_position(mkt, self.c.cfg, "str", self.s, legs, dict(expiry=str(e), spot=spot))


# ------------------------------------------------------------------ book rules
def position_value(mkt, st):
    """Mark-to-market P&L of a position (closed legs at exit, open legs at LTP)."""
    opn = [L for L in st["legs"].values() if L["open"]]
    px = mkt.ltp([f"{L['exchange']}:{L['symbol']}" for L in opn]) if opn else {}
    return sum(leg_pnl(L, px.get(f"{L['exchange']}:{L['symbol']}")) for L in st["legs"].values())


def book_pnl_today(ctx):
    """Today's P&L across strategies: positions opened today in full; older positions vs their 09:20 mark."""
    total = 0.0
    for n in NAMES:
        st = state(n)
        if not st or st.get("status") not in ("open", "closed"):
            continue
        if st.get("status") == "closed" and str(st.get("closed", ""))[:10] != str(ctx.today):
            continue
        v = position_value(ctx.mkt, st) if st.get("status") == "open" else float(st.get("gross") or 0)
        if st["date"] == str(ctx.today):
            total += v
        else:
            key = f"{n}:{st['date']}"
            ctx.marks.setdefault(key, v)
            total += v - ctx.marks[key]
    return total


def daily_loss_check(ctx, t):
    """-Rs 12k across the book flattens everything and stops new entries today. Not evaluated before 09:20."""
    if ctx.halted or not orders_allowed(t):
        return
    try:
        pnl = book_pnl_today(ctx)
    except Exception as e:
        log("book", f"pnl check failed: {e}"); return
    if pnl <= -float(ctx.top["daily_loss_stop"]):
        ctx.halted = True
        log("book", f"DAILY LOSS STOP: book Rs {pnl:,.0f} - flattening all")
        telegram(ctx.cfg, "book", f"⛔ daily loss stop: Rs {pnl:,.0f}. Closing every position; no new entries today")
        for n in NAMES:
            st = state(n)
            if st and st.get("status") == "open":
                s = settings(ctx.cfg, n)
                close_all(ctx.mkt, ctx.cfg, n, s, st, "daily_loss_stop"); finish(ctx.cfg, n, st)


def expectancy_review(cfg):
    """Rolling 3- and 6-month check: below 0.4x the plan pace -> S1 back to 1 lot (then paused), others paused."""
    b = book(); today = now().date(); msgs = []
    for n in NAMES:
        s = settings(cfg, n)
        rows = journal(n)
        for days in (91, 182):
            rr = [r for r in rows if (today - date.fromisoformat(r["exit_date"])).days <= days]
            if len(rr) < 8:
                continue
            got = sum(float(r["net"]) for r in rr); need = 0.4 * float(s["plan_year"]) * days / 365
            if got < need:
                if n == "s1" and not b["downgrade"].get("s1"):
                    b["downgrade"]["s1"] = f"{days}-day net Rs {got:,.0f} < Rs {need:,.0f}"; msgs.append(f"s1 back to 1 lot ({days}d)")
                elif not b["paused"].get(n):
                    b["paused"][n] = f"{days}-day net Rs {got:,.0f} < Rs {need:,.0f}"; msgs.append(f"{n} paused ({days}d)")
                break
    save_book(b)
    if msgs:
        telegram(cfg, "book", "expectancy check: " + "; ".join(msgs) + " - `tppd.py resume <name>` after review")


# ------------------------------------------------------------------ main loop
def market_open_today(mkt):
    """Holiday check after 09:15: today's trade time on the near Nifty future."""
    try:
        fut = sorted([i for i in mkt.instruments("NIFTY") if i["instrument_type"] == "FUT"], key=lambda i: i["expiry"])[0]
        q = mkt.quote([f"NFO:{fut['tradingsymbol']}"])[f"NFO:{fut['tradingsymbol']}"]
        ltt = q.get("last_trade_time")
        return ltt is None or ltt.date() == now().date()
    except Exception:
        return True


def cmd_run():
    import fcntl
    lock = open(os.path.join(BASE, "tppd.lock"), "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return                                            # another run is active (cron re-runs as a watchdog)
    cfg = read_cfg(); top = settings(cfg)
    if not is_trading_day(now().date(), top.get("holidays", [])) or not (at("08:45") <= now() <= at("15:31")):
        return                                            # cron runs every 10 min; only 08:45-15:31 IST counts
    log("run", "start")
    kite = login_retry("15:20", "tppd needs today's login")
    mkt = Market(kite); ctx = Ctx(mkt, cfg)
    while now() < at("09:16", 30):
        time.sleep(5)
    if not market_open_today(mkt):
        log("run", "market closed today (holiday) - exit"); return
    strategies = [S1(ctx), Straddle(ctx, "s2"), ADX(ctx), Straddle(ctx, "sx"), Strangle(ctx)]
    while now() < at("15:31"):
        t = now()
        ctx.cfg = read_cfg()
        daily_loss_check(ctx, t)
        for strat in strategies:
            try:
                strat.step(t)
            except Exception as e:
                log(strat.name, f"step error: {e}")
                if not getattr(strat, "_err_told", False):
                    strat._err_told = True; telegram(ctx.cfg, strat.name, f"⚠️ error: {e} (will keep retrying)")
        time.sleep(2)
    end_of_day(ctx, strategies)


def end_of_day(ctx, strategies):
    for strat in strategies:
        if isinstance(strat, ADX) and strat.ready:
            strat.bars.save_today()
    v = None
    try:
        v = ctx.mkt.ltp([VIX_KEY])[VIX_KEY]
        j = jload("vix_closes.json", {}); j[str(ctx.today)] = v; jsave("vix_closes.json", dict(sorted(j.items())[-40:]))
    except Exception:
        pass
    expectancy_review(ctx.cfg)
    today = [r for r in journal(live_only=False) if r["exit_date"] == str(ctx.today)]
    s1 = state("s1")
    msg = (f"day done: {len(today)} trade(s) closed, est. net Rs {sum(float(r['net']) for r in today):,.0f}"
           + (f" | S1 open: {s1['typ']} {s1['legs']['short']['symbol']} x{s1['lots']} lot(s), expiry {s1['expiry']}"
              if s1 and s1.get("status") == "open" else "") + (f" | VIX {v}" if v else ""))
    log("run", msg); telegram(ctx.cfg, "book", msg)


def cmd_check():
    cfg = read_cfg(); kite = kite_login(cfg); mkt = Market(kite); ctx = Ctx(mkt, cfg)
    p = kite.profile(); print(f"logged in as {p.get('user_name')} ({p.get('user_id')})")
    dte, e = ctx.nifty_dte(); sx_e = mkt.expiries("SENSEX")[0]
    print(f"today {ctx.today} | Nifty expiry {e} (DTE {dte}) | Sensex expiry {sx_e}")
    print(f"  s2 Monday straddle today: {dte == 1} | adx expiry trade today: {dte == 0} | sx Sensex straddle today: {sx_e == ctx.today}")
    print(f"  str strangle entry today: {dte == 2} (enabled={settings(cfg, 'str')['enabled']})")
    s1 = S1(ctx)
    try:
        cs, e1, spot, atm = s1.signal()
        vix = vix_prev_close(mkt); lots = s1_lots(s1.s, vix, len(journal("s1")), ctx.book["downgrade"].get("s1"))
        print(f"  s1 now: call share {cs:.3f} on {e1}, Nifty {spot}, ATM {atm}, VIX prev close {vix} -> {lots} lot(s) "
              f"(live S1 trades so far {len(journal('s1'))}; 2nd lot after {s1.s['second_lot_after']})")
    except Exception as ex:
        print(f"  s1 signal failed: {ex}")
    print(f"  VIX rise yesterday: {vix_rise_yesterday(vix_closes(mkt))}")
    for n in NAMES:
        st = state(n); print(f"  {n}: {'enabled' if settings(cfg, n)['enabled'] else 'off'}, "
                             f"paper={settings(cfg, n)['paper']}, state={st.get('status') if st else 'none'}")
    try:
        m = kite.margins("equity"); print(f"  free margin Rs {m.get('net') or m['available']['live_balance']:,.0f}")
    except Exception:
        pass
    print(f"  book: {book()} | pause files: {paused() or 'none'} | no orders placed")


def cmd_status():
    for n in NAMES:
        st = state(n); print(n, json.dumps(st, indent=1, default=str) if st else "no state")
    print("book", book())
    for r in journal(live_only=False)[-10:]:
        print(r)


def cmd_resume(name):
    b = book(); b["paused"].pop(name, None); b["downgrade"].pop(name, None); save_book(b); print(f"{name} resumed")


def cmd_flat(name):
    cfg = read_cfg(); st = state(name)
    if not st or st.get("status") != "open":
        print("no open position"); return
    kite = kite_login(cfg); mkt = Market(kite); s = settings(cfg, name)
    close_all(mkt, cfg, name, s, st, "manual"); finish(cfg, name, st)


def cmd_skip(day, label):
    datetime.strptime(day, "%Y-%m-%d")
    j = jload("events.json", {"events": []})
    if isinstance(j, list):
        j = {"events": j}
    j.setdefault("events", []).append({"date": day, "label": label or "manual skip", "skip": True})
    jsave("events.json", j); print(f"no entries on {day} ({label})")


if __name__ == "__main__":
    a = sys.argv[1:] or ["check"]
    if a[0] == "run":
        cmd_run()
    elif a[0] == "check":
        cmd_check()
    elif a[0] == "status":
        cmd_status()
    elif a[0] == "resume" and len(a) > 1:
        cmd_resume(a[1])
    elif a[0] == "flat" and len(a) > 1:
        cmd_flat(a[1])
    elif a[0] == "skip" and len(a) > 1:
        cmd_skip(a[1], " ".join(a[2:]))
    else:
        print(__doc__)
