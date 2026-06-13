#!/usr/bin/env bash
# Example EC2 user-data / SSM bootstrap for a Streamclone scraper worker.
set -euo pipefail

APP_DIR="${APP_DIR:-/opt/streamclone-scraper}"
PYTHON="${PYTHON:-python3}"
VENV_DIR="${VENV_DIR:-${APP_DIR}/.venv}"

export DEBIAN_FRONTEND=noninteractive

apt-get update
apt-get install -y --no-install-recommends \
  ca-certificates \
  curl \
  git \
  "${PYTHON}" \
  "${PYTHON}"-venv \
  libgtk-3-0 \
  libx11-xcb1 \
  libasound2 \
  libnss3 \
  libxss1 \
  libgbm1

mkdir -p "${APP_DIR}" /data/sessions /data/camoufox-profile
if [[ ! -d "${APP_DIR}/.git" ]]; then
  git clone "${SCRAPER_REPO:-https://github.com/YOUR_GITHUB_USER/streamclone-scraper.git}" "${APP_DIR}"
fi

cd "${APP_DIR}"
"${PYTHON}" -m venv "${VENV_DIR}"
# shellcheck disable=SC1091
source "${VENV_DIR}/bin/activate"
pip install --upgrade pip
pip install -r requirements.txt
python -m camoufox fetch
python -m playwright install-deps chromium || true

cat >/etc/systemd/system/streamclone-scraper.service <<EOF
[Unit]
Description=Streamclone Scraper Worker
After=network.target

[Service]
Type=simple
WorkingDirectory=${APP_DIR}
Environment=SCRAPER_BROWSER=camoufox
Environment=SESSION_VAULT_DIR=/data/sessions
Environment=CAMOUFOX_PERSISTENT_PROFILE=/data/camoufox-profile
ExecStart=${VENV_DIR}/bin/uvicorn main:app --host 0.0.0.0 --port 8000
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
EOF

systemctl daemon-reload
systemctl enable streamclone-scraper.service
systemctl restart streamclone-scraper.service

echo "Streamclone scraper worker bootstrap complete."
