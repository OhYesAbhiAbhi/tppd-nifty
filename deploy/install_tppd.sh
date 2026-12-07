#!/bin/bash
# Install / update the TPPD weekly book (server/tppd.py) from this repo into ~/algo.
# Run on the server AFTER pulling main:
#   cd ~/tppd-nifty-repo && git fetch -q origin && git checkout -q main && git pull -q origin main && bash deploy/install_tppd.sh
#
# What it does (and nothing else):
#   1. refuses during market hours (09:00-15:45 IST Mon-Fri) unless FORCE=1, and while a bot process runs
#   2. backs up tppd.py, config.json and the crontab into ~/algo/bak_tppd_<stamp>/
#   3. copies tppd.py + test_tppd.py into ~/algo and runs the offline tests (restores the backup if they fail)
#   4. adds a "tppd" section to config.json if there is none (paper=false: live, as Abhineet wants)
#   5. crontab: switches OFF the old ENTRY lines (straddle_live.py, extras.py enter, bias.py enter/sxthu, btst.py run
#      unless BTST still holds a position) so the old
#      bots can't trade the same days; old EXIT lines stay, so any position they still hold exits by its own rules;
#      adds one tppd line (every 10 min, Mon-Fri; tppd.py itself only acts 08:45-15:31 IST and runs one copy at a time)
#   6. logs one line to decisions.md, tags the release (rN) and runs `tppd.py check` (no orders)
# The BTC bot (~/btc_bot) and its crontab lines are never touched.
set -u
ALGO=${TPPD_ALGO:-/home/ubuntu/algo}
REPO=$(cd "$(dirname "$0")/.." && pwd)
STAMP=$(TZ=Asia/Kolkata date +%Y%m%d-%H%M)
BAK="$ALGO/bak_tppd_$STAMP"
fail() { echo; echo "INSTALL STOPPED - $*"; echo "(nothing else was changed)"; exit 1; }

[ -d "$ALGO" ] || fail "no $ALGO"
[ -f "$REPO/server/tppd.py" ] || fail "run this from the tppd-nifty repo (server/tppd.py not found)"

# ---------- 1. install window ----------
HM=$(TZ=Asia/Kolkata date +%H%M); DOW=$(TZ=Asia/Kolkata date +%u)
if [ "$DOW" -le 5 ] && [ "$HM" -ge 0900 ] && [ "$HM" -le 1545 ] && [ "${FORCE:-0}" != 1 ]; then
  fail "market hours (IST $HM). Install after 15:45 or before 09:00."
fi
if pgrep -af "python[0-9.]* .*(straddle_live|extras|bias|btst|tppd)\.py" | grep -v -E "pgrep|install_tppd" ; then
  fail "a bot process from ~/algo is running (listed above). Wait for it to finish."
fi

# ---------- 2. open positions held by the OLD bots (their exit lines stay active) ----------
OPEN=$(cd "$ALGO" && python3 - <<'PY'
import glob, json
out = []
for f in glob.glob("state_*.json"):
    if f.startswith("state_tppd_"):
        continue
    try:
        s = json.load(open(f))
    except Exception:
        continue
    if isinstance(s, dict) and s.get("status") in ("open", "opening", "partly_open"):
        out.append(f)
print(" ".join(out))
PY
)
[ -n "$OPEN" ] && echo "NOTE: old bot positions still open: $OPEN - their exit cron lines are kept, so they exit on their own rules."

# ---------- 3. backup ----------
mkdir -p "$BAK" || fail "cannot create $BAK"
for f in tppd.py test_tppd.py config.json; do [ -f "$ALGO/$f" ] && cp -p "$ALGO/$f" "$BAK/"; done
crontab -l > "$BAK/crontab.txt" 2>/dev/null || true
echo "backup: $BAK"

# ---------- 4. copy + offline tests ----------
cp "$REPO/server/tppd.py" "$REPO/server/test_tppd.py" "$ALGO/" || fail "copy failed"
cd "$ALGO" || fail "no $ALGO"
PY=venv/bin/python; [ -x "$PY" ] || PY=python3
if ! $PY -m unittest test_tppd 2>&1 | tail -4; then :; fi
if ! $PY -m unittest test_tppd >/dev/null 2>&1; then
  for f in tppd.py test_tppd.py; do [ -f "$BAK/$f" ] && cp -p "$BAK/$f" "$ALGO/" || rm -f "$ALGO/$f"; done
  fail "offline tests failed - previous files restored"
fi
echo "tests: OK"

# ---------- 5. config.json: tppd section ----------
$PY - <<'PY' || fail "config.json update failed (backup in $BAK)"
import json
c = json.load(open("config.json"))
if "tppd" not in c:
    c["tppd"] = {"paper": False, "holidays": [],
                 "s1": {"enabled": True}, "s2": {"enabled": True}, "adx": {"enabled": True},
                 "sx": {"enabled": True}, "str": {"enabled": False}}
    json.dump(c, open("config.json.tmp", "w"), indent=2)
    import os; os.replace("config.json.tmp", "config.json")
    print("config.json: tppd section added (live; strangle off)")
else:
    print("config.json: tppd section already there - left as is")
PY

# ---------- 6. crontab ----------
TMP=$(mktemp)
crontab -l 2>/dev/null > "$TMP" || true
python3 - "$TMP" "$ALGO" <<'PY' || fail "crontab edit failed (backup in $BAK)"
import re, sys
p, algo = sys.argv[1], sys.argv[2]
lines = open(p).read().splitlines()
import glob, json, os
btst_open = False
for f in glob.glob(os.path.join(algo, "*btst*state*.json")) + glob.glob(os.path.join(algo, "state*btst*.json")):
    try:
        j = json.load(open(f)); btst_open = btst_open or "open" in json.dumps(j).lower()
    except Exception:
        pass
pat = r"(straddle_live\.py|extras\.py enter|bias\.py enter|bias\.py sxthu" + ("" if btst_open else r"|btst\.py run") + ")"
if btst_open:
    print("crontab: BTST state shows an open position - btst.py line kept so it can exit")
OFF = re.compile(pat)
out, n_off = [], 0
for l in lines:
    if l.strip() and not l.lstrip().startswith("#") and "btc" not in l.lower() and OFF.search(l):
        out.append("#OFF-tppd " + l); n_off += 1
    elif "tppd.py run" in l:
        continue                                  # replaced below
    else:
        out.append(l)
out.append(f"*/10 * * * 1-5 cd {algo} && venv/bin/python tppd.py run >> cron_tppd.log 2>&1 # tppd")
open(p, "w").write("\n".join(out) + "\n")
print(f"crontab: {n_off} old entry line(s) switched off, tppd line added")
PY
crontab "$TMP" || fail "crontab install failed (backup in $BAK/crontab.txt)"
rm -f "$TMP"
crontab -l | grep -E "# tppd|#OFF-tppd" | sed 's/^/   /'

# ---------- 7. log, tag, check ----------
COMMIT=$(git -C "$REPO" rev-parse --short HEAD 2>/dev/null || echo "?")
echo "- $(TZ=Asia/Kolkata date +%Y-%m-%d) installed tppd.py ($COMMIT): weekly book S1/S2/ADX/SX, old entry cron lines off; backup $(basename "$BAK")" >> "$ALGO/decisions.md"
LAST=$(git -C "$REPO" tag -l 'r*' | sed 's/^r//' | grep -E '^[0-9]+$' | sort -n | tail -1)
TAG="r$(( ${LAST:-0} + 1 ))"
if git -C "$REPO" tag "$TAG" 2>/dev/null && git -C "$REPO" push -q origin "$TAG" 2>/dev/null; then echo "release tag: $TAG"; else echo "release tag not pushed (fine)"; fi
echo
echo "=== tppd.py check (dry run, no orders) ==="
$PY tppd.py check 2>&1 | tail -20 || echo "check needs today's Zerodha login - run it again after logging in"
echo
echo "DONE. Undo: crontab $BAK/crontab.txt && cp $BAK/config.json $ALGO/"
