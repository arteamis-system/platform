#!/bin/bash
set -euo pipefail

# Root-only file supplied over SSH after launch. It is excluded from Terraform and cloud-init.
test -s /opt/woodpecker-agent/agent.env
trap 'systemctl poweroff' EXIT
profile=$(< /opt/woodpecker-agent/profile)
case "$profile" in
  standard|disk-heavy|compute-heavy) ;;
  *) printf 'Unknown runner profile: %s\n' "$profile" >&2; exit 1 ;;
esac
docker run --rm --name woodpecker-agent \
  --env-file /opt/woodpecker-agent/agent.env \
  -e WOODPECKER_BACKEND=docker \
  -e WOODPECKER_AGENT_SINGLE_WORKFLOW=true \
  -e WOODPECKER_MAX_WORKFLOWS=1 \
  -e WOODPECKER_GRPC_SECURE=true \
  -e WOODPECKER_GRPC_SKIP_VERIFY=false \
  -e "WOODPECKER_AGENT_LABELS=!qualification=linux-pilot,!runner_profile=$profile" \
  -v /var/run/docker.sock:/var/run/docker.sock \
  woodpeckerci/woodpecker-agent:v3.21.0 agent
