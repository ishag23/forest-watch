#!/usr/bin/env bash
# Install or update Forest Watch on an Ubuntu 24.04 server. Run on your own computer:
#   ./deploy/deploy.sh KEY_FILE SERVER_IP ADDRESS
#   ./deploy/deploy.sh ~/.ssh/forestwatch.pem 203.0.113.7 myforest.duckdns.org
set -euo pipefail

if [ $# -ne 3 ]; then
  echo "Usage: $0 KEY_FILE SERVER_IP ADDRESS" >&2
  exit 1
fi
key=$1 server="ubuntu@$2" address=$3
[ -f "$key" ] || { echo "No key file at $key" >&2; exit 1; }
[[ $address =~ ^[A-Za-z0-9.-]+$ ]] || { echo "Give the address without https://, like myforest.duckdns.org" >&2; exit 1; }

cd "$(dirname "$0")/.."
chmod 600 "$key"
connect=(ssh -i "$key" -o StrictHostKeyChecking=accept-new)
export RSYNC_RSH="ssh -i '$key' -o StrictHostKeyChecking=accept-new"

echo "Copying the code…"
rsync -az --delete --exclude .venv --exclude data --exclude .git --exclude __pycache__ \
  --exclude .pytest_cache --exclude .coverage --exclude '*.egg-info' ./ "$server:app/"

# Only the first time: after that the server's own areas and reviews are the real ones.
if ! "${connect[@]}" "$server" test -d /opt/forestwatch/data/results; then
  echo "Copying your analysed areas…"
  "${connect[@]}" "$server" mkdir -p first-data
  for folder in results layers; do
    [ ! -d "data/$folder" ] || rsync -az "data/$folder" "$server:first-data/"
  done
fi

"${connect[@]}" -t "$server" sudo bash app/deploy/setup.sh "$address"
