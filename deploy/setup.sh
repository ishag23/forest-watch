#!/usr/bin/env bash
# Runs on the server, started by deploy.sh. Safe to run again.
set -euo pipefail

address=$1
from=$(cd "$(dirname "$0")/.." && pwd)
home=/opt/forestwatch
as_app() { sudo -u forestwatch env HOME=$home FW_DATA_DIR=$home/data "$@"; }

echo "Installing system packages…"
export DEBIAN_FRONTEND=noninteractive
apt-get update -q
apt-get install -yq python3-venv caddy rsync curl

if [ ! -f /swapfile ]; then  # room for a build on a 2 GB server
  fallocate -l 4G /swapfile && chmod 600 /swapfile && mkswap /swapfile
  echo '/swapfile none swap sw 0 0' >> /etc/fstab
  swapon /swapfile
fi

id forestwatch >/dev/null 2>&1 || useradd --system --home-dir $home forestwatch
mkdir -p $home/app $home/data
if [ -d "$from/../first-data" ] && [ ! -d $home/data/results ]; then
  cp -R "$from/../first-data/." $home/data/
  rm -r "$from/../first-data"
fi
mkdir -p $home/data/results
rsync -a --delete --exclude .venv --exclude '*.egg-info' "$from/" $home/app/
chown -R forestwatch: $home

echo "Installing Python packages (several minutes the first time)…"
cd $home/app
[ -x .venv/bin/python ] || as_app python3 -m venv .venv
as_app .venv/bin/pip install -q --no-cache-dir torch --index-url https://download.pytorch.org/whl/cpu
as_app .venv/bin/pip install -q --no-cache-dir -e .

cat > /etc/systemd/system/forestwatch.service <<UNIT
[Unit]
Description=Forest Watch
After=network-online.target
Wants=network-online.target

[Service]
User=forestwatch
WorkingDirectory=$home/app
Environment=HOST=127.0.0.1 PORT=8000
Environment=FW_DATA_DIR=$home/data
Environment=FW_ALLOWED_HOSTS=$address,127.0.0.1,localhost
Environment=FW_PUBLIC=1 FW_LOW_MEMORY=1 FW_CHECK_SECONDS=86400
Environment=GDAL_CACHEMAX=64 MALLOC_ARENA_MAX=2
EnvironmentFile=-/etc/forestwatch.env
ExecStart=$home/app/.venv/bin/python -m forestwatch.api
Restart=always
RestartSec=10
NoNewPrivileges=yes

[Install]
WantedBy=multi-user.target
UNIT

cat > /etc/caddy/Caddyfile <<CADDY
$address {
	@files not path /api/events
	encode @files gzip
	reverse_proxy 127.0.0.1:8000
}
CADDY

systemctl daemon-reload
systemctl enable -q forestwatch caddy
systemctl restart forestwatch
systemctl reload-or-restart caddy

echo "Starting…"
for _ in $(seq 60); do
  if curl -fs http://127.0.0.1:8000/api/access >/dev/null; then
    if ! as_app .venv/bin/python -m forestwatch.auth list | grep -qx owner; then
      echo; echo "Your owner key. Press Owner on the page and paste it in to manage the demo:"
      as_app .venv/bin/python -m forestwatch.auth create owner
    fi
    echo; echo "Ready: https://$address (the certificate can take a minute the first time)"
    exit 0
  fi
  sleep 2
done
echo "The app did not start. Its last messages:" >&2
journalctl -u forestwatch -n 30 --no-pager >&2
exit 1
