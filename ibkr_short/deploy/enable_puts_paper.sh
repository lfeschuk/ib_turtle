#!/usr/bin/env bash
# Enable Put Ladder paper orders on the Ubuntu server ([puts] enabled = true, trade = true; mode = "paper").
# Backs up first, copies updated put_broker.py / put_service.py / test_puts.py, runs server tests,
# validates config (ensuring mode == "paper" and all stack caps remain untouched), restarts gapshort,
# and rolls back automatically if any step fails.
set -euo pipefail

HOST="${1:-leonid@leonid-hp-elitebook-840-g6.local}"
DIR="$(cd "$(dirname "$0")/.." && pwd)"

echo "1. Backup and pre-check on ${HOST} ..."
ssh "${HOST}" bash -s <<'REMOTE'
set -euo pipefail
cd ~/gapshort
BK=~/gapshort-backups/$(date +%Y%m%d-%H%M%S)-puts-paper
mkdir -p "$BK/live" "$BK/tests"
cp -p trading_system/live/put_broker.py trading_system/live/put_service.py "$BK/live/"
cp -p tests/test_puts.py "$BK/tests/"
cp -p ~/.config/gapshort/config.toml "$BK/config.toml"
echo "$BK" > ~/gapshort-backups/LATEST
echo "   backup in $BK"
echo "   pre-switch puts-report:"
.venv/bin/python -m trading_system.live.main puts-report --config ~/.config/gapshort/config.toml || true
REMOTE

echo "2. Copy updated Put Ladder files ..."
scp -q "${DIR}/trading_system/live/put_broker.py" "${DIR}/trading_system/live/put_service.py" \
    "${HOST}:~/gapshort/trading_system/live/"
scp -q "${DIR}/tests/test_puts.py" "${HOST}:~/gapshort/tests/"

echo "3. Run tests, set [puts] trade = true, validate, restart ..."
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

for t in test_puts test_zab test_combo test_scoreboard; do
  PYTHONPATH=. .venv/bin/python "tests/$t.py" > "/tmp/sync_$t.log" 2>&1 || { tail -25 "/tmp/sync_$t.log"; rollback "$t failed"; }
  echo "   $t: $(tail -1 "/tmp/sync_$t.log")"
done

.venv/bin/python - <<'PY' || rollback "config edit failed"
from pathlib import Path
import re

p = Path("~/.config/gapshort/config.toml").expanduser()
txt = p.read_text()
m = re.search(r"(?ms)^\[puts\]\s*\n(.*?)(?=^\[|\Z)", txt)
if not m:
    txt = txt.rstrip("\n") + "\n\n[puts]\nenabled = true\ntrade = true\n"
else:
    body = m.group(1)
    if re.search(r"(?m)^\s*trade\s*=", body):
        new_body = re.sub(r"(?m)^(\s*trade\s*=\s*)(?:true|false)\b(.*)$", r"\1true\2", body, count=1)
    else:
        new_body = "trade = true\n" + body
    if re.search(r"(?m)^\s*enabled\s*=", new_body):
        new_body = re.sub(r"(?m)^(\s*enabled\s*=\s*)(?:true|false)\b(.*)$", r"\1true\2", new_body, count=1)
    else:
        new_body = "enabled = true\n" + new_body
    txt = txt[:m.start(1)] + new_body + txt[m.end(1):]
p.write_text(txt)
PY

.venv/bin/python - <<'PY' || rollback "config does not validate"
from trading_system.live.config import load_config

c = load_config("~/.config/gapshort/config.toml")
assert c.mode == "paper", f"expected paper mode, got {c.mode!r}"
assert c.puts.enabled is True and c.puts.trade is True, "puts must have enabled=True and trade=True"
assert c.puts.client_id_offset == 4 and c.puts.max_premium_pct_nlv == 0.01
assert abs(c.sizing.kelly_mult - 0.145) < 1e-9 and c.sizing.max_gross_pct == 0.25 and c.combo.regt_max_util == 0.75
assert c.zab.target_pct_nlv == 0.60 and c.combo.svix_max_pct == 0.125 and c.combo.sgov_as_cash is True
print(f"   config ok: mode={c.mode}, puts enabled={c.puts.enabled}, trade={c.puts.trade} (paper orders), "
      f"clientId={c.client_id + c.puts.client_id_offset}; all caps unchanged")
PY

systemctl --user restart gapshort
sleep 14
[ "$(systemctl --user is-active gapshort)" = "active" ] || rollback "service not active after restart" restart
echo "   gapshort: active"
journalctl --user -u gapshort --since "-16s" --no-pager | grep -v "ib_async" | grep -E "ERROR|Traceback|app on http|Put ladder|puts" | tail -10 | cut -c1-220
REMOTE
echo "Done."
