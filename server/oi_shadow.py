#!/usr/bin/env python3
"""OI-change shadow for S1 — PAPER ONLY. This script never places, modifies or cancels an order.

It tracks four versions of the S1 overnight call/put spread side by side, so they can be compared with the live S1
trades of tppd.py (study: claude/oi-level-vs-change-check.md):

  level   the live S1 rule: 15:00 call share of OI (CE ATM..ATM+250 vs PE ATM-250..ATM) >= 0.60 -> CE, <= 0.40 -> PE
  change     the same strikes, but the OI ADDED today (15:00 vs the 09:15 minute):
             change = dCE / (|dCE| + |dPE|)  (the measure in the study) >= 0.60 -> CE, <= 0.40 -> PE
  change150  the same change rule on the narrower range CE ATM..ATM+150 / PE ATM-150..ATM
  agree      trade only when both agree: level >= 0.55 and change >= 0.60 -> CE; level <= 0.45 and change <= 0.40 -> PE

Everything else copies S1: Nifty, nearest expiry after today, short ATM +/- 100 (OTM2), wing ATM +/- 1000, 1 lot,
entries Mon/Tue/Wed/Fri at 15:00, one open position per version, 09:20 next-morning index check (close if Nifty is
more than 0.30% against the short since entry), otherwise held to expiry and settled at 15:20 like S1.
Prices are Kite LTPs at the decision time; P&L is per lot after estimated charges.

Usage (from ~/algo with the bot's venv):
  venv/bin/python oi_shadow.py run      cron every 10 min 09:10-15:30 Mon-Fri (one copy at a time, lives to 15:31)
  venv/bin/python oi_shadow.py report   totals per version vs live S1 (also written to today's log_oishadow file)
  venv/bin/python oi_shadow.py status   open shadow positions
Files: oi_shadow_state.json, oi_shadow_journal.csv, log_oishadow_YYYYMMDD.txt (readable through /export?f=log_...).
"""
import csv
import os
import sys
import time
from datetime import datetime, timedelta

import tppd as T

NAME = "oishadow"
VARIANTS = ("level", "change", "change150", "agree")
DEF = {"weekdays": [0, 1, 2, 4], "entry": "15:00", "entry_window_min": 10, "check": "09:20", "expiry_exit": "15:20",
       "thr": 0.60, "chg_thr": 0.60, "agree_level": 0.55, "oi_range": 250, "oi_range_narrow": 150, "otm_pts": 100, "wing_pts": 1000,
       "tol_pct": 0.30}
STATE = "oi_shadow_state.json"
JOURNAL = "oi_shadow_journal.csv"
COLS = ["variant", "entry_date", "exit_date", "typ", "expiry", "level", "change", "entry_spot", "exit_spot",
        "short", "short_entry", "short_exit", "wing", "wing_entry", "wing_exit", "qty", "reason", "gross", "charges", "net"]
_LOGF = {}


def log(msg):
    line = f"{T.now():%Y-%m-%d %H:%M:%S} [{NAME}] {msg}"
    print(line, flush=True)
    try:
        p = os.path.join(T.BASE, f"log_oishadow_{T.now():%Y%m%d}.txt")
        if p not in _LOGF:
            _LOGF[p] = open(p, "a")
        _LOGF[p].write(line + "\n"); _LOGF[p].flush()
    except Exception:
        pass


def settings(cfg):
    s = dict(DEF); s.update((cfg.get("oi_shadow") or {})); return s


# ------------------------------------------------------------------ signals (pure, tested)
def change_share(ce_now, ce_open, pe_now, pe_open):
    """Calls' share of today's OI change (15:00 vs the 09:15 minute) on the S1 strikes."""
    return _share(sum(ce_now) - sum(ce_open), sum(pe_now) - sum(pe_open))


def _share(dc, dp):
    """dCE / (|dCE| + |dPE|), as in the 20 Dec study. 1 = only calls added (bearish), 0.5 = equal adds,
    <= 0 when call OI fell. (An earlier version counted unwinding as the opposite side; that measure showed no signal.)"""
    den = abs(dc) + abs(dp)
    return None if den <= 0 else dc / den


def decide(level, chg, s, chg150=None):
    """Which side each version would sell: 'CE', 'PE' or None."""
    thr, cthr, al = float(s["thr"]), float(s["chg_thr"]), float(s["agree_level"])
    out = {"level": None, "change": None, "change150": None, "agree": None}
    if chg150 is not None:
        out["change150"] = "CE" if chg150 >= cthr else ("PE" if chg150 <= 1 - cthr else None)
    if level is not None:
        out["level"] = "CE" if level >= thr else ("PE" if level <= 1 - thr else None)
    if chg is not None:
        out["change"] = "CE" if chg >= cthr else ("PE" if chg <= 1 - cthr else None)
    if level is not None and chg is not None:
        if level >= al and chg >= cthr:
            out["agree"] = "CE"
        elif level <= 1 - al and chg <= 1 - cthr:
            out["agree"] = "PE"
    return out


def position_pnl(pos):
    gross, sell, buy = 0.0, 0.0, 0.0
    for L in pos["legs"].values():
        q = L["qty"]
        if L["side"] == "SELL":
            gross += (L["entry"] - L["exit"]) * q; sell += L["entry"] * q; buy += L["exit"] * q
        else:
            gross += (L["exit"] - L["entry"]) * q; buy += L["entry"] * q; sell += L["exit"] * q
    n = sum(2 if L["exit"] > 0 else 1 for L in pos["legs"].values())
    ch = T.charges(sell, buy, n)
    return round(gross, 2), ch, round(gross - ch, 2)


# ------------------------------------------------------------------ market reads (no orders)
def first_minute_oi(kite, token, day):
    a = datetime(day.year, day.month, day.day, 9, 15, tzinfo=T.IST)
    for i in range(3):
        try:
            time.sleep(0.35)
            rows = kite.historical_data(token, a, a + timedelta(minutes=1), "minute", oi=True)
            return float(rows[0].get("oi") or 0) if rows else None
        except Exception:
            time.sleep(1 + i)
    return None


def snapshot(mkt, s, today):
    exps = [e for e in mkt.expiries("NIFTY") if e > today]
    e = exps[0]; spot = mkt.spot(); atm = mkt.atm("NIFTY", e, spot); rng = float(s["oi_range"])
    ce = [mkt.option("NIFTY", e, k, "CE") for k in mkt.strikes("NIFTY", e) if atm <= k <= atm + rng]
    pe = [mkt.option("NIFTY", e, k, "PE") for k in mkt.strikes("NIFTY", e) if atm - rng <= k <= atm]
    ce, pe = [i for i in ce if i], [i for i in pe if i]
    q = mkt.quote([f"NFO:{i['tradingsymbol']}" for i in ce + pe])
    now_oi = lambda lst: [float(q.get(f"NFO:{i['tradingsymbol']}", {}).get("oi") or 0) for i in lst]
    level = T.call_share(now_oi(ce), now_oi(pe))
    open_ce = [first_minute_oi(mkt.k, i.get("instrument_token"), today) for i in ce]
    open_pe = [first_minute_oi(mkt.k, i.get("instrument_token"), today) for i in pe]
    chg = chg150 = None
    if None not in open_ce + open_pe:
        nc, npe = now_oi(ce), now_oi(pe)
        chg = _share(sum(nc) - sum(open_ce), sum(npe) - sum(open_pe))
        nr = float(s["oi_range_narrow"])
        ic = [j for j, i in enumerate(ce) if float(i["strike"]) <= atm + nr]
        ip = [j for j, i in enumerate(pe) if float(i["strike"]) >= atm - nr]
        chg150 = _share(sum(nc[j] - open_ce[j] for j in ic), sum(npe[j] - open_pe[j] for j in ip))
    return level, chg, chg150, e, spot, atm


def open_paper(mkt, s, typ, e, spot, atm, level, chg, variant, today):
    sgn = 1 if typ == "CE" else -1
    short = mkt.option("NIFTY", e, atm + sgn * float(s["otm_pts"]), typ)
    wk = min(mkt.strikes("NIFTY", e), key=lambda k: abs(k - (atm + sgn * float(s["wing_pts"]))))
    wing = mkt.option("NIFTY", e, wk, typ)
    if not short or not wing:
        return None
    px = mkt.ltp([f"NFO:{short['tradingsymbol']}", f"NFO:{wing['tradingsymbol']}"])
    qty = int(short.get("lot_size") or 65)
    return {"variant": variant, "status": "open", "date": str(today), "expiry": str(e), "typ": typ, "spot": spot,
            "level": None if level is None else round(level, 3), "change": None if chg is None else round(chg, 3),
            "checked": False, "legs": {
                "short": dict(symbol=short["tradingsymbol"], side="SELL", typ=typ, strike=float(short["strike"]),
                              qty=qty, entry=px[f"NFO:{short['tradingsymbol']}"], exit=None, open=True),
                "wing": dict(symbol=wing["tradingsymbol"], side="BUY", typ=typ, strike=float(wing["strike"]),
                             qty=qty, entry=px[f"NFO:{wing['tradingsymbol']}"], exit=None, open=True)}}


def close_legs(mkt, pos, keys, spot, reason, intrinsic_ok=False):
    syms = [f"NFO:{pos['legs'][k]['symbol']}" for k in keys if pos["legs"][k]["open"]]
    px = mkt.ltp(syms) if syms else {}
    for k in keys:
        L = pos["legs"][k]
        if not L["open"]:
            continue
        p = px.get(f"NFO:{L['symbol']}")
        if intrinsic_ok or p is None:
            p = max(0.0, (spot - L["strike"]) if L["typ"] == "CE" else (L["strike"] - spot))
        L.update(open=False, exit=round(float(p), 2), reason=reason)


def finish(cfg, pos, spot, today):
    gross, ch, net = position_pnl(pos)
    pos.update(status="closed", exit_date=str(today), exit_spot=spot, gross=gross, charges=ch, net=net)
    reason = ",".join(sorted({L.get("reason", "") for L in pos["legs"].values()}))
    row = {"variant": pos["variant"], "entry_date": pos["date"], "exit_date": str(today), "typ": pos["typ"],
           "expiry": pos["expiry"], "level": pos["level"], "change": pos["change"], "entry_spot": pos["spot"],
           "exit_spot": spot, "short": pos["legs"]["short"]["symbol"], "short_entry": pos["legs"]["short"]["entry"],
           "short_exit": pos["legs"]["short"]["exit"], "wing": pos["legs"]["wing"]["symbol"],
           "wing_entry": pos["legs"]["wing"]["entry"], "wing_exit": pos["legs"]["wing"]["exit"],
           "qty": pos["legs"]["short"]["qty"], "reason": reason, "gross": gross, "charges": ch, "net": net}
    p = os.path.join(T.BASE, JOURNAL); new = not os.path.exists(p)
    with open(p, "a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=COLS)
        if new:
            w.writeheader()
        w.writerow(row)
    msg = (f"[shadow {pos['variant']}] closed {pos['typ']} spread from {pos['date']} ({reason}): "
           f"net Rs {net:,.0f} per lot")
    log(msg + f" | journal {row}"); T.telegram(cfg, NAME, msg)


# ------------------------------------------------------------------ one pass of the loop (tested)
def step(mkt, cfg, st, t):
    s = settings(cfg); today = t.date(); changed = False
    for v in VARIANTS:
        pos = st.get(v)
        if not pos or pos.get("status") != "open":
            continue
        if not pos["checked"] and pos["date"] != str(today) and t >= T.at(s["check"], day=t):
            spot = mkt.spot(); ag = T.against_pct(pos["typ"], pos["spot"], spot)
            pos["checked"] = True; pos["check_spot"] = spot; changed = True
            if ag > float(s["tol_pct"]):
                log(f"{v}: 09:20 Nifty {spot} is {ag:.2f}% against - paper close")
                close_legs(mkt, pos, ["short", "wing"], spot, "morning"); finish(cfg, pos, spot, today)
            else:
                log(f"{v}: 09:20 Nifty {spot}, {ag:+.2f}% against - hold to expiry")
        if pos.get("status") == "open" and pos["expiry"] == str(today) and t >= T.at(s["expiry_exit"], day=t):
            spot = mkt.spot(); sh = pos["legs"]["short"]; changed = True
            if T.short_itm(sh["typ"], sh["strike"], spot):
                close_legs(mkt, pos, ["short"], spot, "expiry_itm")
                w = mkt.ltp([f"NFO:{pos['legs']['wing']['symbol']}"])[f"NFO:{pos['legs']['wing']['symbol']}"]
                if w >= 1.0:
                    close_legs(mkt, pos, ["wing"], spot, "expiry_wing")
            close_legs(mkt, pos, ["short", "wing"], spot, "expired", intrinsic_ok=True)
            finish(cfg, pos, spot, today)
    start = T.at(s["entry"], day=t)
    if (st.get("entered") != str(today) and start <= t < start + timedelta(minutes=int(s["entry_window_min"]))
            and today.weekday() in s["weekdays"]):
        st["entered"] = str(today); changed = True
        if str(today) in T.skip_dates():
            log("skip date (events.json) - no shadow entries")
        else:
            level, chg, chg150, e, spot, atm = snapshot(mkt, s, today)
            dec = decide(level, chg, s, chg150)
            r3 = lambda x: x if x is None else round(x, 3)
            log(f"15:00 level {r3(level)} change {r3(chg)} change150 {r3(chg150)} (expiry {e}, Nifty {spot}) -> {dec}")
            for v in VARIANTS:
                typ = dec[v]
                if not typ:
                    continue
                if st.get(v) and st[v].get("status") == "open":
                    log(f"{v}: {typ} signal but a {st[v]['typ']} spread from {st[v]['date']} is still open - skip")
                    continue
                pos = open_paper(mkt, s, typ, e, spot, atm, level, chg150 if v == "change150" else chg, v, today)
                if pos:
                    st[v] = pos
                    log(f"{v}: paper SELL {pos['legs']['short']['symbol']} @ {pos['legs']['short']['entry']} / "
                        f"BUY {pos['legs']['wing']['symbol']} @ {pos['legs']['wing']['entry']}")
                    T.telegram(cfg, NAME, f"[shadow {v}] paper {typ} spread: sold {pos['legs']['short']['symbol']} "
                                          f"@ {pos['legs']['short']['entry']} (level {pos['level']}, change {pos['change']})")
    return changed


def cmd_run():
    import fcntl
    lock = open(os.path.join(T.BASE, "oi_shadow.lock"), "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return
    cfg = T.read_cfg(); top = T.settings(cfg)
    if not T.is_trading_day(T.now().date(), top.get("holidays", [])) or not (T.at("09:18") <= T.now() <= T.at("15:31")):
        return
    try:
        kite = T.kite_login(cfg); kite.profile()
    except SystemExit:
        raise
    except Exception as e:
        log(f"login not ready ({e}) - will retry on the next cron run"); return
    mkt = T.Market(kite); log("run start (paper only, no orders)")
    while T.now() < T.at("15:31"):
        cfg = T.read_cfg(); st = T.jload(STATE, {})
        try:
            if step(mkt, cfg, st, T.now()):
                T.jsave(STATE, st)
        except Exception as e:
            log(f"step error: {e}")
        time.sleep(20)


def report_lines():
    p = os.path.join(T.BASE, JOURNAL)
    rows = list(csv.DictReader(open(p))) if os.path.exists(p) else []
    out = [f"OI shadow report {T.now():%Y-%m-%d} (paper, per lot, after charges)"]
    for v in VARIANTS:
        r = [x for x in rows if x["variant"] == v]
        net = sum(float(x["net"]) for x in r); win = sum(float(x["net"]) > 0 for x in r)
        out.append(f"  {v:6s}: {len(r)} trades, {win} wins, net Rs {net:,.0f}")
    try:
        live = T.journal("s1")
        out.append(f"  live S1: {len(live)} trades, net Rs {sum(float(x['net']) for x in live):,.0f} (actual lots)")
    except Exception as e:
        out.append(f"  live S1: journal not readable ({e})")
    return out


if __name__ == "__main__":
    a = sys.argv[1:] or ["status"]
    if a[0] == "run":
        cmd_run()
    elif a[0] == "report":
        for line in report_lines():
            log(line)
    elif a[0] == "status":
        st = T.jload(STATE, {})
        for v in VARIANTS:
            pos = st.get(v)
            print(v, "-" if not pos or pos.get("status") != "open" else
                  f"open {pos['typ']} from {pos['date']}, short {pos['legs']['short']['symbol']} @ {pos['legs']['short']['entry']}")
    else:
        print(__doc__)
