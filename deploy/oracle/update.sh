#!/usr/bin/env bash
# Pull the latest code and Trader skills, update Python packages, restart the app.
#   bash ~/trading-system/deploy/oracle/update.sh
set -euo pipefail
APP_DIR="$HOME/trading-system"
git -C "$APP_DIR" pull --ff-only
[ -d "$HOME/trader-skill/.git" ] && git -C "$HOME/trader-skill" pull --ff-only
"$APP_DIR/bot/venv/bin/pip" install -r "$APP_DIR/bot/requirements.txt" -q
sudo systemctl restart trading-app
sleep 3
systemctl --no-pager --lines=5 status trading-app
