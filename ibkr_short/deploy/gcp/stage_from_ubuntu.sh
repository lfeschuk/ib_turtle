#!/usr/bin/env bash
# PHASE 1 — SAFE TO RUN DURING MARKET HOURS (zero impact on Ubuntu laptop).
# Copies ONLY code, data panels, pinned IB Gateway 1044 binary, JRE, and IBC scripts
# from the Ubuntu laptop to the GCP VM (streamed through this Mac — nothing stored locally).
# Does NOT copy credentials (ibc/config.ini, config.toml, secrets.json) or live SQLite DBs.
# Does NOT touch or restart any running service on Ubuntu, and leaves GCP services STOPPED.
#
# Usage:
#   bash stage_from_ubuntu.sh <gcp-ip-or-host> [ubuntu-host]
set -euo pipefail

GCP_HOST="${1:-}"
UBUNTU_HOST="${2:-leonid@leonid-hp-elitebook-840-g6.local}"
SSH_KEY="${SSH_KEY:-$HOME/.ssh/id_ed25519}"
SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"

if [[ -z "${GCP_HOST}" ]]; then
  echo "Usage: bash $0 <gcp-ip-or-user@host> [ubuntu-user@host]" >&2
  exit 1
fi
if [[ "${GCP_HOST}" != *@* ]]; then
  GCP_HOST="leonid@${GCP_HOST}"
fi

SSH_OPTS=(-F /dev/null -i "${SSH_KEY}" -o BatchMode=yes -o ConnectTimeout=10 -o ServerAliveInterval=15)
GCP_SSH_OPTS=("${SSH_OPTS[@]}" -o StrictHostKeyChecking=accept-new)

echo "==> [1/6] Verifying SSH access to Ubuntu (${UBUNTU_HOST}) and GCP (${GCP_HOST})..."
ssh "${SSH_OPTS[@]}" "${UBUNTU_HOST}" 'echo "   Ubuntu OK: $(hostname)"'
ssh "${GCP_SSH_OPTS[@]}" "${GCP_HOST}" 'echo "   GCP OK:    $(hostname) ($(nproc) vCPU, $(free -m | awk "/^Mem:/{print \$2}") MB RAM)"'

echo "==> [2/6] Running bootstrap_vm.sh on GCP..."
ssh "${GCP_SSH_OPTS[@]}" "${GCP_HOST}" 'bash -s' < "${SCRIPT_DIR}/bootstrap_vm.sh"

echo "==> [3/6] Streaming ~/gapshort (code, data/fund_q.pkl, out/sc_panel.npz, tests — no .venv/backups)..."
ssh "${SSH_OPTS[@]}" "${UBUNTU_HOST}" \
  'tar -C ~ -czf - --exclude="gapshort/.venv" --exclude="gapshort/backups" --exclude="*/__pycache__" --exclude="*/._*" --exclude="*databento*" gapshort' \
  | ssh "${GCP_SSH_OPTS[@]}" "${GCP_HOST}" 'tar -C ~ -xzf - && chmod 700 ~/gapshort'

echo "==> [4/6] Streaming pinned IB Gateway 1044, JRE 17, and IBC 3.24.2 scripts (NO credentials)..."
ssh "${SSH_OPTS[@]}" "${UBUNTU_HOST}" \
  'tar -C ~ -czf - \
    --exclude="ibc/config.ini" \
    --exclude="ibc/config.ini.bak*" \
    --exclude="ibc/backup-*" \
    --exclude="ibc/logs/*" \
    --exclude="ibc/__pycache__" \
    --exclude="Jts/jts.ini" \
    --exclude="Jts/launcher*.log" \
    --exclude="Jts/mgjkdcok*" \
    --exclude="Jts/xmlopt.dat" \
    ibc Jts/ibgateway Jts/jars Jts/.install4j .local/share/i4j_jres' \
  | ssh "${GCP_SSH_OPTS[@]}" "${GCP_HOST}" 'tar -C ~ -xzf - && mkdir -p ~/ibc/logs'

echo "==> [5/6] Creating Python venv on GCP matching Ubuntu exact package versions..."
ssh "${SSH_OPTS[@]}" "${UBUNTU_HOST}" '~/gapshort/.venv/bin/pip list --format=freeze' \
  | ssh "${GCP_SSH_OPTS[@]}" "${GCP_HOST}" 'cat > ~/gapshort/.requirements-freeze.txt'
ssh "${GCP_SSH_OPTS[@]}" "${GCP_HOST}" 'bash -s' <<'REMOTE'
set -euo pipefail
trap 'rm -f ~/gapshort/.requirements-freeze.txt' EXIT
python3 -m venv ~/gapshort/.venv
~/gapshort/.venv/bin/pip install --quiet --upgrade pip
~/gapshort/.venv/bin/pip install --quiet -r ~/gapshort/.requirements-freeze.txt
REMOTE

echo "==> [6/6] Smoke-testing GCP environment (Python tests, Java binary, Xvfb — NO IBKR login)..."
ssh "${GCP_SSH_OPTS[@]}" "${GCP_HOST}" 'bash -s' <<'REMOTE'
set -euo pipefail
echo "   Java version:"
~/".local/share/i4j_jres/Oda-jK0QgTEmVssfllLP/17.0.16.0.101-zulu_64/bin/java" -version 2>&1 | sed 's/^/     /'

echo "   Checking missing shared libs on Java AWT/headless libs:"
JRE_LIB="$HOME/.local/share/i4j_jres/Oda-jK0QgTEmVssfllLP/17.0.16.0.101-zulu_64/lib"
MISSING="$(LD_LIBRARY_PATH="${JRE_LIB}:${JRE_LIB}/server" ldd "${JRE_LIB}/libawt_xawt.so" 2>&1 | grep "not found" || true)"
if [[ -n "${MISSING}" ]]; then
  echo "   WARNING: missing libs:"
  echo "${MISSING}"
  exit 1
fi
echo "     libawt_xawt.so: all deps satisfied"

echo "   Testing Xvfb :99 + openbox..."
export XDG_RUNTIME_DIR="/run/user/$(id -u)"
systemctl --user start xvfb.service openbox.service
sleep 1
DISPLAY=:99 xdpyinfo >/dev/null && echo "     Xvfb :99 OK"
systemctl --user stop openbox.service xvfb.service

echo "   Running bot unit tests:"
cd ~/gapshort
for t in tests/test_*.py; do
  if PYTHONPATH=. .venv/bin/python "$t" > /tmp/gcp_test.log 2>&1; then
    echo "     PASS: $t ($(tail -1 /tmp/gcp_test.log))"
  else
    echo "     FAIL: $t"
    tail -20 /tmp/gcp_test.log | sed 's/^/       /'
    exit 1
  fi
done
rm -f /tmp/gcp_test.log

echo "   Confirming ibgateway & gapshort are STOPPED (safe — Ubuntu still owns IBKR):"
echo "     ibgateway: $(systemctl --user is-active ibgateway.service || true)"
echo "     gapshort:  $(systemctl --user is-active gapshort.service || true)"

echo "   Tuning IB Gateway GC threads for 2-vCPU VM (keeping -Xmx768m):"
VMOPTS=~/Jts/ibgateway/1044/ibgateway.vmoptions
cp -pn "${VMOPTS}" "${VMOPTS}.orig-ubuntu"
sed -i 's/^-XX:ParallelGCThreads=20/-XX:ParallelGCThreads=2/' "${VMOPTS}"
sed -i 's/^-XX:ConcGCThreads=5/-XX:ConcGCThreads=1/' "${VMOPTS}"

echo "   Disk & memory:"
df -h / | tail -1 | sed 's/^/     /'
free -h | sed 's/^/     /'
REMOTE

echo ""
echo "================================================================"
echo "Phase 1 STAGING COMPLETE! Ubuntu laptop was NOT touched."
echo ""
echo "Next steps:"
echo "  1. Authenticate Tailscale on GCP (safe right now):"
echo "       ssh -i ${SSH_KEY} ${GCP_HOST} 'sudo tailscale up --hostname=gapshort-bot && sudo tailscale serve --bg 8787'"
echo "  2. After US market close (>23:35 IST / 16:35 ET), run Phase 2 cutover:"
echo "       bash ${SCRIPT_DIR}/cutover.sh ${GCP_HOST}"
echo "================================================================"
