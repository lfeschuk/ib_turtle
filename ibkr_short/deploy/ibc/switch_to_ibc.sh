#!/usr/bin/env bash
# One-time switch: stop the manually started IB Gateway and run it under IBC (systemd user unit ibgateway.service).
# Skips (and leaves the current IB Gateway running) if no IBKR credentials are stored yet.
# Result goes to ~/ibc/switch.log and, if configured, to the phone (ntfy_url in the bot config).
set -u
LOG="$HOME/ibc/switch.log"
exec >>"$LOG" 2>&1
START="$(date '+%Y-%m-%d %H:%M:%S')"
echo "=== ${START} switch to IBC"

NTFY="$(grep -oP '^ntfy_url\s*=\s*"\Khttps://[^"]+' "$HOME/.config/gapshort/config.toml" 2>/dev/null || true)"
note() {   # note <title> <message>
  echo "$1: $2"
  if [[ -n "$NTFY" ]]; then
    curl -s -m 15 -H "Title: $1" -H "Priority: high" -d "$2" "$NTFY" >/dev/null || true
  fi
}

if ! grep -qE '^IbPassword=.+' "$HOME/ibc/config.ini"; then
  note "IBC switch skipped" "No IBKR login stored yet (run: python3 ~/ibc/set_credentials.py). The current IB Gateway keeps running."
  exit 0
fi
if systemctl --user is-active --quiet ibgateway.service; then
  note "IBC switch" "ibgateway.service is already running: nothing to do."
  exit 0
fi

PATTERN='Jts/ibgateway/'
if pgrep -f "$PATTERN" >/dev/null; then
  echo "stopping the manually started IB Gateway: $(pgrep -f "$PATTERN" | tr '\n' ' ')"
  pkill -TERM -f "$PATTERN" || true
  for _ in $(seq 1 45); do
    pgrep -f "$PATTERN" >/dev/null || break
    sleep 2
  done
  if pgrep -f "$PATTERN" >/dev/null; then
    echo "still running after 90 s: SIGKILL"
    pkill -KILL -f "$PATTERN" || true
    sleep 3
  fi
fi

systemctl --user daemon-reload
systemctl --user enable --now ibgateway.service

# Success = both bots connect after the switch (up to 6 minutes; the bots retry every <= 2 minutes).
for _ in $(seq 1 36); do
  sleep 10
  LOGS="$(journalctl --user -u gapshort --since "$START" --no-pager 2>/dev/null)"
  if grep -q "Connected to TWS" <<<"$LOGS" && grep -q "Dux connected to TWS" <<<"$LOGS"; then
    note "IBC switch OK" "IB Gateway now runs under IBC; both bots reconnected. Daily restart 23:45, Sunday full re-login 13:00."
    exit 0
  fi
done
DIS="$(journalctl --user -u gapshort --since "$START" --no-pager 2>/dev/null | grep -c 'disclaimer' || true)"
note "IBC switch: bots NOT connected" "IB Gateway under IBC did not connect within 6 min (disclaimer errors: ${DIS}). Check the PC screen and ~/ibc/logs; to undo: systemctl --user disable --now ibgateway and start IB Gateway from the desktop icon."
exit 1
