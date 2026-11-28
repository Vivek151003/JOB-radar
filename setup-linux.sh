#!/usr/bin/env bash
# JobRadar setup for Ubuntu / Debian desktops. Run once:  bash setup-linux.sh
set -e
cd "$(dirname "$0")"

echo "[1/4] Checking system packages..."
missing=()
python3 -c "import venv, ensurepip" 2>/dev/null || missing+=(python3-venv python3-pip)
command -v notify-send >/dev/null || missing+=(libnotify-bin)
command -v xdg-open   >/dev/null || missing+=(xdg-utils)
if [ ${#missing[@]} -gt 0 ]; then
  echo "Installing: ${missing[*]} (needs your password)"
  sudo apt-get update -qq && sudo apt-get install -y "${missing[@]}"
fi

echo "[2/4] Creating a private Python environment and installing Playwright..."
python3 -m venv .venv
.venv/bin/pip install -q --upgrade pip playwright
if ! command -v google-chrome >/dev/null && ! command -v google-chrome-stable >/dev/null; then
  echo "Google Chrome not found; installing Playwright's Chromium instead (may ask for your password)..."
  .venv/bin/python -m playwright install --with-deps chromium || .venv/bin/python -m playwright install chromium
fi

echo "[3/4] First scan. A browser window opens for a few minutes, please don't close it..."
.venv/bin/python jobradar.py scan --force

echo "[4/4] Starting JobRadar in the background (it also starts automatically when you log in)..."
.venv/bin/python jobradar.py install

xdg-open http://127.0.0.1:8765 >/dev/null 2>&1 || true
echo
echo "Done. Open http://127.0.0.1:8765 and click Preferences to set your experience, salary, cities and roles."
