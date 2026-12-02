#!/bin/bash
set -euo pipefail
host=$1
cd /opt/woodpecker

docker network inspect woodpecker >/dev/null 2>&1 || docker network create woodpecker
docker volume inspect caddy-data >/dev/null 2>&1 || docker volume create caddy-data
docker pull caddy:2.11.9-alpine

docker run --rm -e "WOODPECKER_PUBLIC_HOST=$host" \
  -v /opt/woodpecker/Caddyfile:/etc/caddy/Caddyfile:ro caddy:2.11.9-alpine \
  caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile

if ! docker container inspect woodpecker-proxy >/dev/null 2>&1; then
  docker run -d --name woodpecker-proxy --restart unless-stopped --network woodpecker \
    -e "WOODPECKER_PUBLIC_HOST=$host" \
    -v /opt/woodpecker/Caddyfile:/etc/caddy/Caddyfile:ro -v caddy-data:/data \
    -p 80:80 -p 443:443 caddy:2.11.9-alpine
else
  docker exec woodpecker-proxy caddy reload --config /etc/caddy/Caddyfile
fi
