#!/usr/bin/env bash
set -euo pipefail
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
cd "$(dirname "$0")/.."
unset DISPATCH_ENVIRONMENT

# A service manifest resolves to a production VM deploy
export MANIFEST="$work"/service.yml
export EVENT_NAME=push
export REF_NAME=deploy/prod
export REPO=devsecops-playground-org/tasmil-ai
cat >"$work"/service.yml <<'YML'
project: tasmil
component: ai
type: service
runtime: python
package_manager: poetry
test:
  command: pytest
  coverage_min: 60
deploy:
  target: vm
  registry_user: deploy-bot
  environments:
    staging:   { branch: deploy/staging }
    production: { branch: deploy/prod }
YML
export GITHUB_OUTPUT="$work"/out.env GITHUB_STEP_SUMMARY="$work"/summary.md
: >"$work"/out.env
./actions/load-manifest/parse.sh
cat "$work"/out.env
grep -qx 'environment=production' "$work"/out.env
grep -qx 'should_build=true' "$work"/out.env
grep -qx 'should_deploy=true' "$work"/out.env
grep -qx 'remote_path=/opt/tasmil/ai' "$work"/out.env
grep -qx 'registry_user=deploy-bot' "$work"/out.env
grep -qx 'image=ghcr.io/devsecops-playground-org/tasmil-ai' "$work"/out.env

# Legacy staging pushes and dispatches cannot deploy
export MANIFEST="$work"/service.yml
export REF_NAME=deploy/staging
export REPO=arteamis-system/backend
export GITHUB_OUTPUT="$work"/retired.env GITHUB_STEP_SUMMARY="$work"/summary.md
: >"$GITHUB_OUTPUT"
EVENT_NAME=push ./actions/load-manifest/parse.sh
grep -qx 'environment=' "$GITHUB_OUTPUT"
grep -qx 'should_build=false' "$GITHUB_OUTPUT"
grep -qx 'should_deploy=false' "$GITHUB_OUTPUT"
grep -qx 'should_soak=false' "$GITHUB_OUTPUT"
if EVENT_NAME=workflow_dispatch DISPATCH_ENVIRONMENT=staging ./actions/load-manifest/parse.sh; then
  echo "::error::retired environment accepted"
  exit 1
fi

# A pull request never deploys
export MANIFEST="$work"/service.yml
export EVENT_NAME=pull_request
export REF_NAME=feature/x
export REPO=devsecops-playground-org/tasmil-ai
export GITHUB_OUTPUT="$work"/out2.env GITHUB_STEP_SUMMARY="$work"/summary.md
: >"$work"/out2.env
./actions/load-manifest/parse.sh
grep -qx 'environment=' "$work"/out2.env
grep -qx 'should_deploy=false' "$work"/out2.env

# Production from main deploys only on a dispatch that names it
export REPO=arteamis-system/backend
cat >"$work"/main.yml <<'YML'
project: arteamis
component: backend
deploy:
  target: vm
  service: backend
  phases: [db-bootstrap, db-backup, db-migrate, db-finalize]
  services: [backend, worker]
  migration_phase: db-migrate
  ship: [infra]
  preflight: test -f .env.infra
  environments:
    production: { branch: main, trigger: dispatch, url: https://api.example.test }
YML
export MANIFEST="$work"/main.yml GITHUB_STEP_SUMMARY="$work"/summary.md
run() { : >"$GITHUB_OUTPUT"; EVENT_NAME="$1" REF_NAME="$2" DISPATCH_ENVIRONMENT="$3" ./actions/load-manifest/parse.sh; }

export GITHUB_OUTPUT="$work"/push.env
run push main ""
grep -qx 'should_deploy=false' "$work"/push.env   # a merge to main is not a release

export GITHUB_OUTPUT="$work"/plain-dispatch.env
run workflow_dispatch main ""
grep -qx 'should_deploy=false' "$work"/plain-dispatch.env

export GITHUB_OUTPUT="$work"/release.env
run workflow_dispatch main production
cat "$work"/release.env
grep -qx 'environment=production' "$work"/release.env
grep -qx 'should_deploy=true' "$work"/release.env
grep -qx 'phases=db-bootstrap db-backup db-migrate db-finalize' "$work"/release.env
grep -qx 'services=backend worker' "$work"/release.env
grep -qx 'migration_phase=db-migrate' "$work"/release.env
grep -qx 'ship=infra' "$work"/release.env
grep -qx 'preflight=test -f .env.infra' "$work"/release.env

export GITHUB_OUTPUT="$work"/wrong-ref.env
if run workflow_dispatch feature/x production; then
  echo "::error::a production release from a non-main ref was accepted"
  exit 1
fi

# A mirror frontend resolves its mirror branch per environment
export MANIFEST="$work"/web.yml
export EVENT_NAME=workflow_dispatch
export REF_NAME=main
export DISPATCH_ENVIRONMENT=production
export REPO=arteamis-system/web
cat >"$work"/web.yml <<'YML'
project: arteamis
component: frontend
type: frontend
deploy:
  target: mirror
  mirror: { repo: deployer/web, user: deployer }
  environments:
    production: { branch: main, trigger: dispatch, mirror_branch: main }
YML
export GITHUB_OUTPUT="$work"/web.env GITHUB_STEP_SUMMARY="$work"/summary.md
: >"$work"/web.env
./actions/load-manifest/parse.sh
grep -qx 'should_deploy=true' "$work"/web.env
grep -qx 'should_build=false' "$work"/web.env
grep -qx 'mirror_repo=deployer/web' "$work"/web.env
grep -qx 'mirror_branch=main' "$work"/web.env
printf 'project: a\ncomponent: b\ndeploy:\n  target: mirror\n' >"$work"/web-bad.yml
if MANIFEST="$work"/web-bad.yml ./actions/load-manifest/parse.sh; then
  echo "::error::a mirror target without a mirror repo was accepted"
  exit 1
fi

# An invalid manifest fails loudly
unset DISPATCH_ENVIRONMENT
export MANIFEST="$work"/bad.yml
export EVENT_NAME=push
export REF_NAME=main
export REPO=devsecops-playground-org/x
export GITHUB_OUTPUT="$work"/out3.env GITHUB_STEP_SUMMARY="$work"/summary.md
printf 'component: api\ntype: service\n' >"$work"/bad.yml
: >"$work"/out3.env
if ./actions/load-manifest/parse.sh; then
  echo "::error::parser accepted a manifest with no project field"
  exit 1
fi
echo "Rejected as expected."
