#!/bin/bash
# Root-owned bootstrap invoked by the trusted dispatcher over pinned SSH.
# stdin contains a Docker config scoped to pull only the private CD plugins.
set -euo pipefail
umask 077
[[ $(findmnt -no FSTYPE /run) == tmpfs ]]
[[ $1 =~ ^ghcr\.io/arteamis-system/backend-cd-(image|release)@sha256:[a-f0-9]{64}$ ]]
role=${BASH_REMATCH[1]}
credentials=$(mktemp -d /run/backend-pull.XXXXXXXX)
trap 'rm -rf "$credentials"' EXIT
cat >"$credentials/config.json"
docker --config "$credentials" pull "$1"
docker image inspect "$1" >/dev/null
rm -rf "$credentials"
trap - EXIT
if [[ $role == release ]]; then
  [[ $# == 1 ]]
  exit 0
fi
[[ $2 =~ ^moby/buildkit@sha256:[a-f0-9]{64}$ ]]
# The reviewed rootless variant uses UID 1000. The dedicated VM has no
# instance profile. No host network, privileged container or Docker socket.
docker pull "$2"
[[ $(docker image inspect --format '{{.Config.User}}' "$2")  =~ ^1000(:1000)?$ ]]
if docker container inspect backend-buildkit >/dev/null 2>&1; then
  [[ $(docker inspect --format '{{.Config.Image}}' backend-buildkit) == "$2" ]]
else
  install -d -o 1000 -g 1000 -m 0700 /run/buildkit
  docker run -d --rm --name backend-buildkit --user 1000:1000 \
    --security-opt seccomp=unconfined --security-opt apparmor=unconfined \
    --security-opt systempaths=unconfined \
    -v /run/buildkit:/run/backend-socket "$2" \
    --addr unix:///run/backend-socket/buildkitd.sock --oci-worker-snapshotter=native
fi
for _ in {1..30}; do
  if [[ -S /run/buildkit/buildkitd.sock ]] && docker exec backend-buildkit \
      buildctl --addr unix:///run/backend-socket/buildkitd.sock debug workers >/dev/null; then
    # Only the plugin receives a bind mount of this socket.
    chgrp 65532 /run/buildkit/buildkitd.sock
    chmod 0660 /run/buildkit/buildkitd.sock
    exit 0
  fi
  sleep 1
done
exit 1
