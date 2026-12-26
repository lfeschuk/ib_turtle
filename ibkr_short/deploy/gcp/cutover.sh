#!/usr/bin/env bash
# PHASE 2 — RUN AFTER US MARKET CLOSE (>23:35 IST / 16:35 ET, or weekend).
# Cleanly stops & disables the bot + IB Gateway on the Ubuntu laptop, checkpoints
# all SQLite WAL databases, streams state + credentials straight from Ubuntu -> GCP
# (never written to disk on this Mac), starts the stack on GCP, and verifies health.
#
# Usage:
#   bash cutover.sh <gcp-ip-or-user@host> [ubuntu-user@host] [--force]
set -euo pipefail

GCP_HOST=""
UBUNTU_HOST="leonid@leonid-hp-elitebook-840-g6.local"
FORCE=0
SSH_KEY="${SSH_KEY:-$HOME/.ssh/id_ed25519}"

for arg in "$@"; do
  case "${arg}" in
    --force) FORCE=1 ;;
    *)
      if [[ -z "${GCP_HOST}" ]]; then
        GCP_HOST="${arg}"
      else
        UBUNTU_HOST="${arg}"
      fi
      ;;
  esac
done

if [[ -z "${GCP_HOST}" ]]; then
  echo "Usage: bash $0 <gcp-ip-or-user@host> [ubuntu-user@host] [--force]" >&2
  exit 1
fi
if [[ "${GCP_HOST}" != *@* ]]; then
  GCP_HOST="leonid@${GCP_HOST}"
fi

# Market-hours safety guard: block Mon-Fri 09:20-16:30 America/New_York unless --force.
if [[ "${FORCE}" -ne 1 ]]; then
  MARKET_STATE="$(python3 - <<'PY'
from datetime import datetime
from zoneinfo import ZoneInfo
now = datetime.now(ZoneInfo("America/New_York"))
wd = now.weekday()  # 0=Mon..6=Sun
hhmm = now.hour * 100 + now.minute
if wd < 5 and 920 <= hhmm < 1630:
    print(f"OPEN:{now.strftime('%a %Y-%m-%d %H:%M %Z')}")
else:
    print(f"CLOSED:{now.strftime('%a %Y-%m-%d %H:%M %Z')}")
PY
)"
  if [[ "${MARKET_STATE}" == OPEN:* ]]; then
    echo "REFUSING CUTOVER: US market/reconciliation window is active (${MARKET_STATE#OPEN:})." >&2
    echo "Run after 16:30 ET (23:30 IST), or pass --force if you really want a mid-session restart." >&2
    exit 1
  fi
  echo "==> Market guard OK (${MARKET_STATE#CLOSED:})."
fi

SSH_OPTS=(-F /dev/null -i "${SSH_KEY}" -o BatchMode=yes -o ConnectTimeout=10 -o ServerAliveInterval=15)

echo "==> [1/6] Checking connectivity and verifying GCP was staged..."
ssh "${SSH_OPTS[@]}" "${UBUNTU_HOST}" 'echo "   Ubuntu OK: $(hostname)"'
ssh "${SSH_OPTS[@]}" "${GCP_HOST}" 'test -x ~/gapshort/.venv/bin/python && test -d ~/Jts/ibgateway/1044 && echo "   GCP staged OK: $(hostname)"'

echo "==> [2/6] Stopping & disabling gapshort + ibgateway on Ubuntu (prevents dual-login kickout)..."
ssh "${SSH_OPTS[@]}" "${UBUNTU_HOST}" 'bash -s' <<'REMOTE'
set -euo pipefail
export XDG_RUNTIME_DIR="/run/user/$(id -u)"
systemctl --user stop gapshort.service ibgateway-relogin.timer ibgateway.service || true
systemctl --user disable gapshort.service ibgateway-relogin.timer ibgateway.service || true
sleep 3

# Confirm stopped before checkpointing SQLite DBs.
for u in gapshort.service ibgateway.service; do
  st="$(systemctl --user is-active "$u" || true)"
  if [[ "$st" == "active" ]]; then
    echo "ERROR: $u is still active on Ubuntu!" >&2
    exit 1
  fi
done

echo "   Checkpointing SQLite WAL files..."
python3 - <<'PY'
import glob, os, sqlite3
for path in sorted(glob.glob(os.path.expanduser("~/.local/share/gapshort/*.db"))):
    con = sqlite3.connect(path)
    res = con.execute("PRAGMA wal_checkpoint(TRUNCATE);").fetchone()
    con.close()
    print(f"     {os.path.basename(path)}: checkpoint={res}")
PY

echo "   Saving rollback archive on Ubuntu..."
TS="$(date +%Y%m%d-%H%M%S)"
mkdir -p ~/gapshort-backups
BK="${HOME}/gapshort-backups/pre-gcp-cutover-${TS}.tar.gz"
umask 077
tar -C ~ -czf "${BK}" .local/share/gapshort .config/gapshort ibc/config.ini Jts/jts.ini
chmod 600 "${BK}"
echo "     backup: ${BK}"
REMOTE

echo "==> [3/6] Streaming live code delta (if any changed since staging)..."
ssh "${SSH_OPTS[@]}" "${UBUNTU_HOST}" \
  'tar -C ~ -czf - --exclude="*/__pycache__" --exclude="*/._*" gapshort/trading_system gapshort/out/sc_panel.npz gapshort/data/fund_q.pkl' \
  | ssh "${SSH_OPTS[@]}" "${GCP_HOST}" 'tar -C ~ -xzf -'

echo "==> [4/6] Streaming state DBs + configs + IBKR creds Ubuntu -> GCP (in-memory pipe only)..."
ssh "${SSH_OPTS[@]}" "${UBUNTU_HOST}" \
  'tar -C ~ -czf - --exclude="*databento*" .local/share/gapshort .config/gapshort ibc/config.ini Jts/jts.ini Jts/mgjkdcok*' \
  | ssh "${SSH_OPTS[@]}" "${GCP_HOST}" 'umask 077 && tar -C ~ -xzf - && chmod 700 ~/.config/gapshort ~/.local/share/gapshort && chmod 600 ~/.config/gapshort/* ~/ibc/config.ini ~/.local/share/gapshort/*.db'

echo "==> [5/6] Validating config and starting headless stack on GCP..."
ssh "${SSH_OPTS[@]}" "${GCP_HOST}" 'bash -s' <<'REMOTE'
set -euo pipefail
export XDG_RUNTIME_DIR="/run/user/$(id -u)"

cd ~/gapshort
PORT="$(.venv/bin/python - <<'PY'
from trading_system.live.config import load_config
c = load_config("~/.config/gapshort/config.toml")
print(c.tws_port)
PY
)"
echo "   config.toml validated (tws_port=${PORT})"

systemctl --user daemon-reload
systemctl --user enable --now xvfb.service openbox.service ibgateway.service ibgateway-relogin.timer

echo "   Waiting up to 120s for IB Gateway API port ${PORT}..."
READY=0
for i in $(seq 1 60); do
  if ss -tln | grep -qE "[:.]${PORT}[[:space:]]"; then
    READY=1
    echo "   IB Gateway listening on port ${PORT} after $((i*2))s"
    break
  fi
  sleep 2
done
if [[ "${READY}" -ne 1 ]]; then
  echo "ERROR: IB Gateway did not open port ${PORT} within 120s." >&2
  echo "--- Recent ibgateway journal ---" >&2
  journalctl --user -u ibgateway.service -n 30 --no-pager >&2
  echo "--- Latest IBC log ---" >&2
  ls -t ~/ibc/logs/*.txt 2>/dev/null | head -1 | xargs -r tail -30 >&2
  exit 1
fi

systemctl --user enable --now gapshort.service
sleep 15
REMOTE

echo "==> [6/6] Verifying GCP health, memory, and Tailscale..."
ssh "${SSH_OPTS[@]}" "${GCP_HOST}" 'bash -s' <<'REMOTE'
set -euo pipefail
export XDG_RUNTIME_DIR="/run/user/$(id -u)"
echo "   Services:"
for u in xvfb.service openbox.service ibgateway.service gapshort.service ibgateway-relogin.timer; do
  printf "     %-28s %s\n" "$u" "$(systemctl --user is-active "$u" || true)"
done
echo "   HTTP health (127.0.0.1:8787):"
curl -fsS -o /dev/null -w "     HTTP %{http_code}\n" http://127.0.0.1:8787/ || echo "     (check logs)"
echo "   Memory & Swap:"
free -h | sed 's/^/     /'
echo "   Recent gapshort logs:"
journalctl --user -u gapshort.service -n 25 --no-pager | sed 's/^/     /'
echo "   Tailscale serve:"
tailscale serve status 2>&1 | sed 's/^/     /' || true
REMOTE

echo ""
echo "================================================================"
echo "CUTOVER COMPLETE!"
echo "  - Ubuntu laptop services are STOPPED and DISABLED (backup kept in ~/gapshort-backups/)."
echo "  - GCP VM is now running IB Gateway + gapshort."
echo "  - Wait ~30s and check your phone PWA on Tailscale HTTPS + run a reconciliation check."
echo ""
echo "Instant rollback to Ubuntu (if ever needed):"
echo "  ssh -i ${SSH_KEY} ${GCP_HOST} 'systemctl --user disable --now gapshort ibgateway ibgateway-relogin.timer'"
echo "  ssh -i ${SSH_KEY} ${UBUNTU_HOST} 'systemctl --user enable --now ibgateway ibgateway-relogin.timer && sleep 25 && systemctl --user enable --now gapshort'"
echo "================================================================"
