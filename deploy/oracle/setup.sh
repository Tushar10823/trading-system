#!/usr/bin/env bash
# One-time setup of the trading app on an Ubuntu 24.04 cloud machine:
# Oracle Cloud Always Free (deploy/oracle/README.md) or Google Cloud e2-micro (deploy/gcp/README.md).
#
#   curl -fsSL https://raw.githubusercontent.com/Tushar10823/trading-system/feat/unified-app/deploy/oracle/setup.sh -o setup.sh
#   bash setup.sh
#
# It installs Python, Caddy (HTTPS) and the Trader skills, asks for your Alpaca paper DATA keys,
# your SEC name/email and an app password (typed here on the server, never sent anywhere else),
# then runs the app as a service that restarts on crashes and reboots.
# Safe to run again: it keeps keys, settings and data that already exist.
set -euo pipefail

REPO_URL="${REPO_URL:-https://github.com/Tushar10823/trading-system.git}"
BRANCH="${BRANCH:-feat/unified-app}"
SKILLS_URL="${SKILLS_URL:-https://github.com/Jakeschincariol/trader-skill.git}"
APP_DIR="$HOME/trading-system"
SKILLS_DIR="$HOME/trader-skill"
ENV_FILE=/etc/trading-app.env
SERVICE=/etc/systemd/system/trading-app.service

say() { printf '\n\033[1;32m== %s\033[0m\n' "$*"; }

[ "$(id -u)" -ne 0 ] || { echo "Run as the normal 'ubuntu' user, not root (it uses sudo where needed)."; exit 1; }
. /etc/os-release
[ "${VERSION_ID:-}" = "24.04" ] || echo "Note: tested on Ubuntu 24.04; this is ${PRETTY_NAME:-unknown}."

say "Installing system packages"
export DEBIAN_FRONTEND=noninteractive
sudo apt-get update -y
sudo -E apt-get install -y python3-venv python3-pip git curl poppler-utils iptables-persistent \
  debian-keyring debian-archive-keyring apt-transport-https gnupg
if ! command -v caddy >/dev/null; then
  curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/gpg.key' | sudo gpg --dearmor --yes -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
  curl -1sLf 'https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt' | sudo tee /etc/apt/sources.list.d/caddy-stable.list >/dev/null
  sudo apt-get update -y && sudo -E apt-get install -y caddy
fi

if [ "$(awk '/MemTotal/{print $2}' /proc/meminfo)" -lt 2000000 ] && ! swapon --show | grep -q /swapfile; then
  say "Small machine: adding 2 GB swap so pandas can install"
  sudo fallocate -l 2G /swapfile && sudo chmod 600 /swapfile && sudo mkswap /swapfile >/dev/null && sudo swapon /swapfile
  grep -q '^/swapfile' /etc/fstab || echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab >/dev/null
fi

say "Getting the code ($BRANCH)"
if [ -d "$APP_DIR/.git" ]; then
  git -C "$APP_DIR" fetch origin && git -C "$APP_DIR" checkout "$BRANCH" && git -C "$APP_DIR" pull --ff-only
else
  git clone --branch "$BRANCH" "$REPO_URL" "$APP_DIR"
fi
if [ -d "$SKILLS_DIR/.git" ]; then git -C "$SKILLS_DIR" pull --ff-only; else git clone --depth 1 "$SKILLS_URL" "$SKILLS_DIR"; fi

say "Python packages (a few minutes on the free ARM machine)"
python3 -m venv "$APP_DIR/bot/venv"
"$APP_DIR/bot/venv/bin/pip" install --upgrade pip -q
"$APP_DIR/bot/venv/bin/pip" install -r "$APP_DIR/bot/requirements.txt" -q

say "Alpaca paper keys (market data; the app never sends Alpaca orders unless you start it with --us-auto-trade)"
if [ ! -f "$APP_DIR/bot/.env" ]; then
  read -rp "  Alpaca PAPER API key ID: " AK
  read -rsp "  Alpaca PAPER secret key (hidden): " AS; echo
  umask 077
  printf 'ALPACA_API_KEY=%s\nALPACA_SECRET_KEY=%s\nALPACA_BASE_URL=https://paper-api.alpaca.markets\n' "$AK" "$AS" > "$APP_DIR/bot/.env"
  umask 022
  unset AK AS
else
  echo "  bot/.env already exists: kept."
fi

say "Trader settings"
mkdir -p "$APP_DIR/trader"
if [ ! -f "$APP_DIR/trader/config.json" ]; then
  read -rp "  SEC identity, your name and email (e.g. Tushar you@example.com): " UA
  read -rp "  Budget in dollars [100]: " BUDGET; BUDGET="${BUDGET:-100}"
  UA="$UA" BUDGET="$BUDGET" python3 - "$APP_DIR/trader/config.json" <<'PY'
import json, os, sys
cfg = {"budget": float(os.environ["BUDGET"]), "cash_buffer_pct": 10, "max_position_pct": 25, "max_order_usd": 2000,
       "min_order_usd": 5, "max_orders_per_day": 10, "fractional": True, "broker": "alpaca", "paper": True,
       "blocked": [], "allow_options": False, "allow_margin": False, "allow_short": False,
       "sec_user_agent": os.environ["UA"]}
json.dump(cfg, open(sys.argv[1], "w"), indent=2)
PY
else
  echo "  trader/config.json already exists: kept."
fi

say "App password and service settings"
if ! sudo test -f "$ENV_FILE"; then
  echo "  Choose the password you will type on your phone (10+ characters)."
  HASH="$(cd "$APP_DIR/bot" && ./venv/bin/python app.py --hash-password | tail -1)"
  SECRET="$(openssl rand -hex 32)"
  printf 'TRADING_APP_PASSWORD_HASH=%s\nTRADING_APP_SECRET=%s\nTRADER_SKILLS=%s\nPYTHONUNBUFFERED=1\n' \
    "$HASH" "$SECRET" "$SKILLS_DIR" | sudo tee "$ENV_FILE" >/dev/null
  sudo chmod 600 "$ENV_FILE"
  unset HASH SECRET
else
  echo "  $ENV_FILE already exists: kept (delete it and re-run to change the password)."
fi

say "Service: runs the app now and after every reboot"
sudo tee "$SERVICE" >/dev/null <<EOF
[Unit]
Description=Trading app (US + India boards, scorecard, simulated broker)
After=network-online.target
Wants=network-online.target

[Service]
User=$USER
WorkingDirectory=$APP_DIR/bot
EnvironmentFile=$ENV_FILE
ExecStart=$APP_DIR/bot/venv/bin/python -u app.py --host 127.0.0.1 --port 8790
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
EOF
sudo systemctl daemon-reload
sudo systemctl enable --now trading-app
sudo systemctl restart trading-app

say "Opening ports 80 and 443 on this machine"
# Oracle's Ubuntu image ends INPUT with a REJECT rule: the new rules must go above it.
# (Google Cloud's image has no such rule; there the rules are simply added and harmless.)
for port in 443 80; do
  if ! sudo iptables -C INPUT -p tcp --dport "$port" -m state --state NEW -j ACCEPT 2>/dev/null; then
    reject_at="$(sudo iptables -L INPUT --line-numbers -n | awk '$2=="REJECT"{print $1; exit}')"
    if [ -n "$reject_at" ]; then
      sudo iptables -I INPUT "$reject_at" -p tcp --dport "$port" -m state --state NEW -j ACCEPT
    else
      sudo iptables -A INPUT -p tcp --dport "$port" -m state --state NEW -j ACCEPT
    fi
  fi
done
sudo netfilter-persistent save >/dev/null

say "HTTPS address"
IP="$(curl -fsS https://api.ipify.org)"
HOST="${APP_HOST:-${IP//./-}.sslip.io}"
sudo tee /etc/caddy/Caddyfile >/dev/null <<EOF
$HOST {
	encode gzip
	reverse_proxy 127.0.0.1:8790
}
EOF
sudo systemctl reload caddy || sudo systemctl restart caddy

say "Done"
cat <<EOF
  Open on your phone:  https://$HOST
  (The first visit can take a minute while Caddy gets the HTTPS certificate.
   If it never loads, ports 80 and 443 are closed in the cloud firewall:
   Oracle: deploy/oracle/README.md step 3 · Google Cloud: deploy/gcp/README.md step 3.)

  Logs:    journalctl -u trading-app -f
  Update:  bash $APP_DIR/deploy/oracle/update.sh
EOF
