#!/bin/bash
set -euo pipefail

# Root-only file supplied over SSH after launch. It is excluded from Terraform and cloud-init.
test -s /opt/woodpecker-agent/agent.env
trap 'systemctl poweroff' EXIT
task=$(< /opt/woodpecker-agent/task)
if [[ ! $task =~ ^[a-z]+(-[a-z]+)*$ ]]; then
  printf 'Invalid runner task label
' >&2
  exit 1
fi
backend_options=()
case "$task" in
  gol-app-release|gol-platform-release)
    backend_options=(-e WOODPECKER_BACKEND_DOCKER_VOLUMES=/var/run/docker.sock:/var/run/docker.sock)
    ;;
esac
docker run --rm --name woodpecker-agent \
  --env-file /opt/woodpecker-agent/agent.env \
  "${backend_options[@]}" \
  -e WOODPECKER_BACKEND=docker \
  -e WOODPECKER_AGENT_SINGLE_WORKFLOW=true \
  -e WOODPECKER_MAX_WORKFLOWS=1 \
  -e WOODPECKER_GRPC_SECURE=true \
  -e WOODPECKER_GRPC_SKIP_VERIFY=false \
  -e "WOODPECKER_AGENT_LABELS=!qualification=linux-pilot,!runner_task=$task" \
  -v /var/run/docker.sock:/var/run/docker.sock \
  woodpeckerci/woodpecker-agent:v3.21.0 agent
# Keep tmpfs available for the controller's SSH pickup. The worker expiry timer
# remains armed. Errors still take the EXIT trap and terminate immediately.
if [[ $task == backend-image ]]; then
  trap - EXIT
  systemd-run --unit=backend-receipt-expire --on-active=5min /usr/bin/systemctl poweroff
fi
