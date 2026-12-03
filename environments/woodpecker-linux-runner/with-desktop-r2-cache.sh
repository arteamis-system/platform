#!/usr/bin/env bash
# Wrap a trusted Desktop build without exposing R2 credentials to its subprocesses.
set -euo pipefail

if [[ $# -lt 3 || $2 != -- ]]; then
  printf 'Usage: %s <cache-target> -- <build-command> [args...]\n' "$0" >&2
  exit 2
fi

target=$1
shift 2
[[ $target =~ ^desktop-[a-z0-9-]{1,38}$ ]] || exit 2
if [[ -n ${RUSTC_WRAPPER:-} ]]; then
  printf 'Clear the existing RUSTC_WRAPPER before using the Desktop cache.\n' >&2
  exit 2
fi

runner_dir=$(cd -- "$(dirname -- "$0")" && pwd)
cache_config=${R2_CACHE_ENV_FILE:?Set R2_CACHE_ENV_FILE to the private cache configuration}
sccache_binary=${SCCACHE_BINARY:-sccache}
command -v "$sccache_binary" >/dev/null
test -r "$cache_config"

# A short, unique path isolates this cache server from any other build on the Mac.
scratch=$(mktemp -d /tmp/arteamis-build-cache.XXXXXX)
export SCCACHE_DIR="$scratch/cache"
export SCCACHE_SERVER_UDS="$scratch/sccache.sock"
export SCCACHE_CACHE_SIZE="${SCCACHE_CACHE_SIZE:-1G}"
# Some release crates compile for longer than the daemon's default idle timeout.
export SCCACHE_IDLE_TIMEOUT=0
export RUSTC_WRAPPER="$sccache_binary"
export CARGO_INCREMENTAL=0
unset R2_CACHE_ACCESS_KEY_ID R2_CACHE_SECRET_ACCESS_KEY

cleanup() {
  "$sccache_binary" --stop-server >/dev/null 2>&1 || true
  rm -rf -- "$scratch"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

snapshot() (
  set -a
  # shellcheck disable=SC1090
  source "$cache_config"
  set +a
  python3 "$runner_dir/r2-cache.py" "$1" "$target" "$SCCACHE_DIR"
)

if ! snapshot restore; then
  printf 'R2 cache restore failed. Starting a cold build.\n' >&2
fi
"$@"
if ! "$sccache_binary" --show-stats; then
  printf 'Build succeeded. sccache statistics are unavailable.\n' >&2
fi
if "$sccache_binary" --stop-server >/dev/null 2>&1 && [[ -d $SCCACHE_DIR ]]; then
  if ! snapshot save; then
    printf 'Build succeeded. R2 cache save failed.\n' >&2
  fi
fi
