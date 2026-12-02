#!/bin/bash
set -euo pipefail

# Start the host-side deadline before installing Docker or accepting work.
systemd-run --unit=woodpecker-expire --on-active=90min /usr/bin/systemctl poweroff
dnf install -y docker
systemctl enable --now docker
install -d -m 0700 /opt/woodpecker-agent
printf '%s\n' '${runner_profile}' > /opt/woodpecker-agent/profile
