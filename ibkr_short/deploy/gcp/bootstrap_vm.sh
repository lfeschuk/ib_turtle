#!/usr/bin/env bash
# Runs ON the fresh Ubuntu 24.04 GCP VM as user `leonid` (with passwordless sudo).
# Idempotent: safe to re-run. Does NOT start or enable ibgateway/gapshort.
set -euo pipefail

TIMEZONE="${TIMEZONE:-Asia/Jerusalem}"
SWAP_GB="${SWAP_GB:-4}"
USER_NAME="$(id -un)"

echo "==> [1/7] Setting timezone to ${TIMEZONE} (matches Ubuntu laptop & IB Gateway 23:45/23:50 schedule)..."
sudo timedatectl set-timezone "${TIMEZONE}"

echo "==> [2/7] Configuring ${SWAP_GB} GB swap file (prevents OOM during Java/apt spikes)..."
if [[ ! -f /swapfile ]]; then
  sudo fallocate -l "${SWAP_GB}G" /swapfile
  sudo chmod 600 /swapfile
  sudo mkswap /swapfile
  sudo swapon /swapfile
  if ! grep -q '^/swapfile ' /etc/fstab; then
    echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab >/dev/null
  fi
else
  sudo swapon /swapfile 2>/dev/null || true
fi
sudo tee /etc/sysctl.d/99-gapshort-swap.conf >/dev/null <<'EOF'
vm.swappiness=10
vm.vfs_cache_pressure=50
EOF
sudo sysctl -p /etc/sysctl.d/99-gapshort-swap.conf >/dev/null

echo "==> [3/7] Installing headless X11/Java libs, Python 3.12 venv, SQLite, ufw..."
export DEBIAN_FRONTEND=noninteractive
sudo apt-get update -qq
sudo apt-get install -y -qq \
  xvfb openbox x11-utils x11vnc xauth \
  libxtst6 libxrender1 libxi6 libxext6 libfreetype6 fontconfig fonts-dejavu-core \
  libasound2t64 libxkbcommon0 libgtk-3-0t64 libglib2.0-0 libgl1 \
  python3-venv python3-pip sqlite3 rsync curl ca-certificates unzip jq ufw

# Disable automatic unattended reboots so Ubuntu never restarts mid-trading-session.
sudo tee /etc/apt/apt.conf.d/51gapshort-unattended >/dev/null <<'EOF'
Unattended-Upgrade::Automatic-Reboot "false";
EOF

# Cap journald disk usage on the 20 GB boot disk.
sudo mkdir -p /etc/systemd/journald.conf.d
sudo tee /etc/systemd/journald.conf.d/50-gapshort.conf >/dev/null <<'EOF'
[Journal]
SystemMaxUse=500M
RuntimeMaxUse=100M
EOF
sudo systemctl restart systemd-journald

echo "==> [4/7] Configuring ufw firewall (deny inbound except SSH & tailscale0)..."
sudo ufw default deny incoming
sudo ufw default allow outgoing
sudo ufw allow 22/tcp comment "SSH (can be removed once Tailscale SSH is confirmed)"
sudo ufw allow in on tailscale0 comment "Tailscale private mesh"
sudo ufw --force enable

echo "==> [5/7] Installing Tailscale (auth happens separately via sudo tailscale up)..."
if ! command -v tailscale >/dev/null 2>&1; then
  curl -fsSL https://tailscale.com/install.sh | sh
fi
sudo systemctl enable --now tailscaled

echo "==> [6/7] Enabling systemd user lingering and preparing directories..."
sudo loginctl enable-linger "${USER_NAME}"
mkdir -p "${HOME}/gapshort" "${HOME}/ibc" "${HOME}/Jts" "${HOME}/bin" \
         "${HOME}/.local/share/i4j_jres" \
         "${HOME}/.config/systemd/user"
mkdir -p -m 700 "${HOME}/.config/gapshort" "${HOME}/.local/share/gapshort"
chmod 700 "${HOME}/gapshort"

echo "==> [7/7] Writing headless systemd user units (left STOPPED & DISABLED until cutover)..."
cat > "${HOME}/.config/systemd/user/xvfb.service" <<'EOF'
[Unit]
Description=Virtual X framebuffer (:99) for headless IB Gateway

[Service]
Type=simple
ExecStart=/usr/bin/Xvfb :99 -screen 0 1280x1024x24 -nolisten tcp -ac
Restart=always
RestartSec=5

[Install]
WantedBy=default.target
EOF

cat > "${HOME}/.config/systemd/user/openbox.service" <<'EOF'
[Unit]
Description=Minimal window manager on :99 so IB Gateway/IBC Swing dialogs behave cleanly
After=xvfb.service
Requires=xvfb.service

[Service]
Type=simple
Environment=DISPLAY=:99
ExecStartPre=/bin/sleep 1
ExecStart=/usr/bin/openbox
Restart=always
RestartSec=5

[Install]
WantedBy=default.target
EOF

cat > "${HOME}/.config/systemd/user/ibgateway.service" <<'EOF'
[Unit]
Description=IB Gateway under IBC on headless Xvfb :99 (auto-login, daily restart 23:45)
After=network-online.target xvfb.service openbox.service
Wants=network-online.target openbox.service
Requires=xvfb.service

[Service]
Type=simple
Environment=DISPLAY=:99
ExecStart=%h/ibc/gatewaystart.sh -inline
# IBC handles the daily restart itself; if IB Gateway exits for any other reason, start it again.
Restart=always
RestartSec=60
TimeoutStopSec=90
KillMode=mixed

[Install]
WantedBy=default.target
EOF

cat > "${HOME}/.config/systemd/user/ibgateway-relogin.service" <<'EOF'
[Unit]
Description=Daily fresh password login for IB Gateway (restarts ibgateway.service)
# Why: the gateway 23:45 auto-restart logs in with a saved session token, and that
# token only survives ONE restart. Every second consecutive token restart is
# rejected by IBKR ("session kicked out") and the gateway hangs on an
# "Unrecognized Username or Password" dialog. A daily full restart makes IBC do a
# password login, so the token restart is always the first one after it.
# PAPER ONLY: a live account would need a phone approval on every password login.

[Service]
Type=oneshot
ExecStart=/usr/bin/systemctl --user restart ibgateway.service
EOF

cat > "${HOME}/.config/systemd/user/ibgateway-relogin.timer" <<'EOF'
[Unit]
Description=Restart IB Gateway daily at 23:50 local (5 min after its own 23:45 auto-restart)

[Timer]
OnCalendar=*-*-* 23:50:00
AccuracySec=10s
Persistent=false

[Install]
WantedBy=timers.target
EOF

cat > "${HOME}/.config/systemd/user/gapshort.service" <<'EOF'
[Unit]
Description=Gap-short trading service and phone app
After=network-online.target ibgateway.service
Wants=network-online.target

[Service]
WorkingDirectory=%h/gapshort
ExecStart=%h/gapshort/.venv/bin/python -m trading_system.live.main run --config %h/.config/gapshort/config.toml
Restart=always
RestartSec=15
UMask=0077
NoNewPrivileges=true

[Install]
WantedBy=default.target
EOF

# On-demand localhost-only VNC helper for inspecting IB Gateway over an SSH tunnel:
#   ssh -L 5900:127.0.0.1:5900 leonid@<vm> ~/bin/ib-vnc.sh
cat > "${HOME}/bin/ib-vnc.sh" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
PASSFILE="$(mktemp)"
chmod 600 "${PASSFILE}"
trap 'rm -f "${PASSFILE}"' EXIT
PASS="$(python3 -c 'import secrets; print(secrets.token_urlsafe(12))')"
printf '%s\n' "${PASS}" > "${PASSFILE}"
echo "One-time VNC password (connect via SSH tunnel to 127.0.0.1:5900): ${PASS}"
echo "Waiting up to 120s for a single client connection (Ctrl-C to cancel)..."
exec x11vnc -display :99 -listen 127.0.0.1 -localhost -passwdfile "${PASSFILE}" -once -timeout 120 -noxdamage
EOF
chmod 700 "${HOME}/bin/ib-vnc.sh"

# Ensure user systemd bus works even on first SSH login.
export XDG_RUNTIME_DIR="/run/user/$(id -u)"
systemctl --user daemon-reload

echo ""
echo "==> Bootstrap complete!"
free -h
df -h /
timedatectl show -p Timezone --value
