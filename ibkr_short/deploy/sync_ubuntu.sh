#!/usr/bin/env bash
# Push the agreed changes to the Ubuntu server: short cap 25%, Kelly 0.145, cash instead of SGOV, Kelly step-up
# reminder, SVIX margin preview. Backs up first; rolls back if a test, the config check or the restart fails.
# Run it when the bot is flat (after the close or before the open): the restart interrupts open intraday trades.
set -euo pipefail

HOST="${1:-leonid@leonid-hp-elitebook-840-g6.local}"
DIR="$(cd "$(dirname "$0")/.." && pwd)"
LIVE_FILES=(config.py combo_service.py zab_service.py daily_check.py)
TEST_FILES=(test_zab.py test_combo.py)

echo "1. Backup on ${HOST} ..."
ssh "${HOST}" bash -s <<'REMOTE'
set -euo pipefail
cd ~/gapshort
BK=~/gapshort-backups/$(date +%Y%m%d-%H%M%S)
mkdir -p "$BK/live" "$BK/tests"
cp -p trading_system/live/config.py trading_system/live/combo_service.py trading_system/live/zab_service.py \
      trading_system/live/daily_check.py "$BK/live/"
cp -p tests/test_zab.py tests/test_combo.py "$BK/tests/"
cp -p ~/.config/gapshort/config.toml "$BK/config.toml"
echo "$BK" > ~/gapshort-backups/LATEST
echo "   backup in $BK"
REMOTE

echo "2. Copy code ..."
for f in "${LIVE_FILES[@]}"; do scp -q "${DIR}/trading_system/live/${f}" "${HOST}:~/gapshort/trading_system/live/"; done
for f in "${TEST_FILES[@]}"; do scp -q "${DIR}/tests/${f}" "${HOST}:~/gapshort/tests/"; done

echo "3. Test, update config, restart ..."
ssh "${HOST}" bash -s <<'REMOTE'
set -uo pipefail
cd ~/gapshort
BK=$(cat ~/gapshort-backups/LATEST)
rollback() {
  echo "ROLLBACK ($1): restoring $BK"
  cp -p "$BK"/live/*.py trading_system/live/
  cp -p "$BK"/tests/*.py tests/
  cp -p "$BK/config.toml" ~/.config/gapshort/config.toml
  if [ "${2:-}" = "restart" ]; then systemctl --user restart gapshort; sleep 8; systemctl --user is-active gapshort; fi
  exit 1
}
for t in test_combo test_zab test_scoreboard; do
  PYTHONPATH=. .venv/bin/python "tests/$t.py" > "/tmp/sync_$t.log" 2>&1 || { tail -25 "/tmp/sync_$t.log"; rollback "$t failed"; }
  echo "   $t: $(tail -1 "/tmp/sync_$t.log")"
done

.venv/bin/python - <<'PY' || rollback "config edit failed"
from pathlib import Path
import re

p = Path("~/.config/gapshort/config.toml").expanduser()
txt = p.read_text()
txt, n1 = re.subn(r"(?m)^kelly_mult\s*=\s*[0-9.]+", "kelly_mult = 0.145", txt)          # [sizing]: 1/12 step-in
txt, n2 = re.subn(r"(?m)^max_gross_pct\s*=\s*[0-9.]+", "max_gross_pct = 0.25", txt)      # [sizing] and [dux]
txt, n3 = re.subn(r"(?m)^regt_max_util\s*=\s*[0-9.]+", "regt_max_util = 0.75", txt)      # [combo]: unchanged
if re.search(r"(?m)^sgov_as_cash\s*=", txt):
    txt = re.sub(r"(?m)^sgov_as_cash\s*=\s*\w+", "sgov_as_cash = true", txt)
else:
    txt = re.sub(r"(?m)^(regt_max_util\s*=.*)$", r"\1\nsgov_as_cash = true", txt, count=1)
assert n1 == 1 and n2 == 2 and n3 == 1 and "sgov_as_cash = true" in txt, (n1, n2, n3)
p.write_text(txt)
PY

.venv/bin/python - <<'PY' || rollback "config does not validate"
from trading_system.live.config import load_config

c = load_config("~/.config/gapshort/config.toml")
assert abs(c.sizing.kelly_mult - 0.145) < 1e-9 and c.sizing.max_gross_pct == 0.25 and c.dux.max_gross_pct == 0.25
assert c.combo.regt_max_util == 0.75 and c.combo.sgov_as_cash is True and c.combo.svix_max_pct == 0.125
assert c.zab.target_pct_nlv == 0.60
print(f"   config ok: kelly_mult {c.sizing.kelly_mult}, short cap {c.sizing.max_gross_pct}/{c.dux.max_gross_pct}, "
      f"3P cap {c.combo.regt_max_util}, sgov_as_cash {c.combo.sgov_as_cash}, ZAB {c.zab.target_pct_nlv}")
PY

systemctl --user restart gapshort
sleep 12
[ "$(systemctl --user is-active gapshort)" = "active" ] || rollback "service not active after restart" restart
echo "   gapshort: active"
journalctl --user -u gapshort --since "-12s" --no-pager | grep -E "ERROR|Traceback|morning ready|connected" | tail -8 | cut -c1-200
REMOTE
echo "Done."
