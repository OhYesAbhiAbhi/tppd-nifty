#!/bin/bash
# Install the OI-change shadow (server/oi_shadow.py) - PAPER ONLY, it never places an order.
# Run on the server AFTER pulling main:
#   cd ~/tppd-nifty-repo && git fetch -q origin && git checkout -q main && git pull -q origin main && bash deploy/install_oi_shadow.sh
#
# What it does (and nothing else):
#   1. refuses during market hours (09:00-15:45 IST Mon-Fri) unless FORCE=1
#   2. backs up any existing oi_shadow.py and the crontab into ~/algo/bak_oishadow_<stamp>/
#   3. copies oi_shadow.py + test_oi_shadow.py into ~/algo and runs their offline tests (undone if they fail)
#   4. adds one cron line tagged "# oishadow" (every 10 min 09:10-15:30 Mon-Fri; one copy at a time)
#   5. logs one line to decisions.md
# tppd.py, its config, its positions and the BTC bot are not touched.
set -u
ALGO=${TPPD_ALGO:-/home/ubuntu/algo}
REPO=$(cd "$(dirname "$0")/.." && pwd)
STAMP=$(TZ=Asia/Kolkata date +%Y%m%d-%H%M)
BAK="$ALGO/bak_oishadow_$STAMP"
fail() { echo; echo "INSTALL STOPPED - $*"; echo "(nothing else was changed)"; exit 1; }

[ -d "$ALGO" ] || fail "no $ALGO"
[ -f "$REPO/server/oi_shadow.py" ] || fail "run this from the tppd-nifty repo (server/oi_shadow.py not found)"
[ -f "$ALGO/tppd.py" ] || fail "tppd.py is not installed in $ALGO (the shadow reuses its Kite helpers)"

HM=$(TZ=Asia/Kolkata date +%H%M); DOW=$(TZ=Asia/Kolkata date +%u)
if [ "$DOW" -le 5 ] && [ "$HM" -ge 0900 ] && [ "$HM" -le 1545 ] && [ "${FORCE:-0}" != 1 ]; then
  fail "market hours (IST $HM). Install after 15:45 or before 09:00."
fi

mkdir -p "$BAK" || fail "cannot create $BAK"
for f in oi_shadow.py test_oi_shadow.py; do [ -f "$ALGO/$f" ] && cp -p "$ALGO/$f" "$BAK/"; done
crontab -l > "$BAK/crontab.txt" 2>/dev/null || true
echo "backup: $BAK"

cp "$REPO/server/oi_shadow.py" "$REPO/server/test_oi_shadow.py" "$ALGO/" || fail "copy failed"
cd "$ALGO" || fail "no $ALGO"
PY=venv/bin/python; [ -x "$PY" ] || PY=python3
$PY -m unittest test_oi_shadow 2>&1 | tail -3
if ! $PY -m unittest test_oi_shadow >/dev/null 2>&1; then
  for f in oi_shadow.py test_oi_shadow.py; do [ -f "$BAK/$f" ] && cp -p "$BAK/$f" "$ALGO/" || rm -f "$ALGO/$f"; done
  fail "offline tests failed - previous files restored"
fi
echo "tests: OK"

TMP=$(mktemp)
crontab -l 2>/dev/null | grep -v "oi_shadow.py run" > "$TMP" || true
echo "*/10 9-15 * * 1-5 cd $ALGO && venv/bin/python oi_shadow.py run >> cron_oishadow.log 2>&1 # oishadow" >> "$TMP"
crontab "$TMP" || fail "crontab install failed (backup in $BAK/crontab.txt)"
rm -f "$TMP"
crontab -l | grep "# oishadow" | sed 's/^/   /'

COMMIT=$(git -C "$REPO" rev-parse --short HEAD 2>/dev/null || echo "?")
echo "- $(TZ=Asia/Kolkata date +%Y-%m-%d) installed oi_shadow.py ($COMMIT): PAPER S1 versions level/change/change150/agree, no orders; backup $(basename "$BAK")" >> "$ALGO/decisions.md"
echo
echo "DONE. First paper entries: next Mon/Tue/Wed/Fri at 15:00. Undo: crontab $BAK/crontab.txt && rm $ALGO/oi_shadow.py"
