#!/bin/bash
set -euo pipefail

for attempt in {1..12}; do
  if dnf install -y docker; then break; fi
  if [[ $attempt -eq 12 ]]; then exit 1; fi
  sleep 10
done
systemctl enable --now docker
install -d -m 0750 /opt/woodpecker
install -d -m 0700 /var/lib/woodpecker
