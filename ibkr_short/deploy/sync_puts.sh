#!/usr/bin/env bash
# Push the Put Ladder to the Ubuntu server in SHADOW mode ([puts] enabled = true, trade = false: no orders).
# Backs up first; rolls back the changed files and the config if a test, the config check or the restart fails.
set -euo pipefail

HOST="${1:-leonid@leonid-hp-elitebook-840-g6.local}"
DIR="$(cd "$(dirname "$0")/.." && pwd)"
CHANGED=(config.py broker.py zab_service.py main.py)
NEW=(put_rules.py put_journal.py put_broker.py put_service.py)

echo "1. Backup on ${HOST} ..."
ssh "${HOST}" bash -s <<'REMOTE'
set -euo pipefail
cd ~/gapshort
BK=~/gapshort-backups/$(date +%Y%m%d-%H%M%S)-puts
mkdir -p "$BK/live"
cp -p trading_system/live/config.py trading_system/live/broker.py trading_system/live/zab_service.py \
      trading_system/live/main.py "$BK/live/"
cp -p ~/.config/gapshort/config.toml "$BK/config.toml"
echo "$BK" > ~/gapshort-backups/LATEST
echo "   backup in $BK"
REMOTE

echo "2. Copy code ..."
for f in "${CHANGED[@]}" "${NEW[@]}"; do scp -q "${DIR}/trading_system/live/${f}" "${HOST}:~/gapshort/trading_system/live/"; done
scp -q "${DIR}/tests/test_puts.py" "${HOST}:~/gapshort/tests/"

echo "3. Test, update config, restart ..."
ssh "${HOST}" bash -s <<'REMOTE'
set -uo pipefail
cd ~/gapshort
BK=$(cat ~/gapshort-backups/LATEST)
rollback() {
  echo "ROLLBACK ($1): restoring $BK"
  cp -p "$BK"/live/*.py trading_system/live/
  cp -p "$BK/config.toml" ~/.config/gapshort/config.toml
  if [ "${2:-}" = "restart" ]; then systemctl --user restart gapshort; sleep 8; systemctl --user is-active gapshort; fi
  exit 1
}
for t in test_puts test_zab test_combo test_scoreboard; do
  PYTHONPATH=. .venv/bin/python "tests/$t.py" > "/tmp/sync_$t.log" 2>&1 || { tail -25 "/tmp/sync_$t.log"; rollback "$t failed"; }
  echo "   $t: $(tail -1 "/tmp/sync_$t.log")"
done
.venv/bin/python -c "import trading_system.live.main" || rollback "main does not import"

.venv/bin/python - <<'PY' || rollback "config edit failed"
from pathlib import Path
import re

p = Path("~/.config/gapshort/config.toml").expanduser()
txt = p.read_text()
if not re.search(r"(?m)^\[puts\]", txt):
    txt = txt.rstrip("\n") + (
        "\n\n# Put Ladder crash insurance (trading_system/live/put_rules.py): ~2x NLV of XSP puts 30% below the market.\n"
        "# trade = false is SHADOW mode: picks, sizes and triggers are journaled (puts-<mode>.db), no orders are sent.\n"
        "[puts]\nenabled = true\ntrade = false\n")
    p.write_text(txt)
PY

.venv/bin/python - <<'PY' || rollback "config does not validate"
from trading_system.live.config import load_config

c = load_config("~/.config/gapshort/config.toml")
assert c.puts.enabled is True and c.puts.trade is False, "puts must be enabled in shadow mode"
assert c.puts.client_id_offset == 4 and c.puts.max_premium_pct_nlv == 0.01
assert abs(c.sizing.kelly_mult - 0.145) < 1e-9 and c.sizing.max_gross_pct == 0.25 and c.combo.regt_max_util == 0.75
assert c.zab.target_pct_nlv == 0.60 and c.combo.svix_max_pct == 0.125 and c.combo.sgov_as_cash is True
print(f"   config ok: puts enabled {c.puts.enabled}, trade {c.puts.trade} (shadow), clientId {c.client_id + c.puts.client_id_offset}; "
      f"other settings unchanged")
PY

systemctl --user restart gapshort
sleep 14
[ "$(systemctl --user is-active gapshort)" = "active" ] || rollback "service not active after restart" restart
echo "   gapshort: active"
journalctl --user -u gapshort --since "-14s" --no-pager | grep -v "ib_async" | grep -E "ERROR|Traceback|app on http|Put ladder|puts" | tail -8 | cut -c1-220
REMOTE
echo "Done."
