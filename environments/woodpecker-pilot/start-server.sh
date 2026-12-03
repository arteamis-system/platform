#!/bin/bash
set -euo pipefail

cd /opt/woodpecker
test -s server.env
docker volume inspect woodpecker-data >/dev/null 2>&1 || docker volume create woodpecker-data
docker pull woodpeckerci/woodpecker-server:v3.21.0
if ! docker container inspect woodpecker >/dev/null 2>&1; then
  docker run -d --name woodpecker --restart unless-stopped --network woodpecker \
    --env-file /opt/woodpecker/server.env -v woodpecker-data:/var/lib/woodpecker \
    woodpeckerci/woodpecker-server:v3.21.0
fi
