# Backend controller installation

The Backend release route is for protected pushes to main in repo 3. It requires
the Backend controller signer, SSH receiver and both immutable plugin images
from the reviewed Backend scripts/woodpecker_cd revision. Keep the GitHub
publisher disabled during Woodpecker production delivery. No staging job runs.

1. Install dispatch.py, backend_cd.py, prepare-backend.sh and run-agent.sh together
   in /opt/woodpecker/dispatcher. Preserve the existing capacity, SSH verification,
   AWS identity controls and exclusive lock. Run under the dispatcher service with
   umask 0077. Allow enough time for cold image pulls and signing, which execute
   synchronously inside reconciliation. Confirm the current 300 second service
   deadline on a cold guest before enabling the route.
2. Create /var/lib/backend-cd and /var/lib/backend-cd/receipts with mode 0700.
   Protect /opt/backend-cd and /etc/backend-cd from worker writes. Install the
   reviewed executable sign.sh and github-token in /opt/backend-cd. The latter
   must return one short-lived Backend-only GitHub App contents-read token to
   stdout. Do not enable tracing. Install gh, crane, cosign, jq, sha256sum and cmp
   in /opt/backend-cd/bin or the system PATH. Use only reviewed pinned tools.
3. Provision these controller files under /etc/backend-cd. Keep private material
   mode 0600. Never place it in the repo, user data, agent environment or logs.

   | File | Content |
   | --- | --- |
   | docker/config.json | auths.ghcr.io.auth containing the package-only account's Docker Basic credential |
   | cosign.key, cosign.password, cosign.pub | Local encrypted signing key, password, pinned public key |
   | buildkit-image | Reviewed rootless linux/amd64 moby/buildkit@sha256 digest including the repository prefix |
   | workflows/{checks,image,release}.yaml | Exact bytes of the three independently reviewed Backend workflows |
   | release.json | Only VM_HOST, VM_KEY, VM_KNOWN_HOSTS and CUTOVER, all nonempty strings. Enable with woodpecker-production-v1 after approval |

4. Keep the release classes limited to push in repo 3 class_events. Set the
   two non-sensitive admission canaries and install the restricted ubuntu
   receiver as described by the Backend README. Restrict direct production
   SSH access to the release guest's approved egress. Confirm Docker pull
   using registrytoken, private plugin availability by digest, GitHub App
   permissions and the exact configuration response from Woodpecker 3.21.
   No other agent may be eligible for these labels.
5. The dispatcher preloads the reviewed plugin using a scoped GHCR pull grant
   on tmpfs. Only the image VM starts [rootless BuildKit](https://github.com/moby/buildkit/blob/master/docs/rootless.md)
   as UID 1000. Its isolated container requires seccomp, AppArmor and systempaths
   exceptions. Verify user namespaces, Docker support, native snapshotter, disk
   space, metadata isolation and the pinned image user on the guest AMI.
   The plugin receives only the build socket and its own credentials and output.
   The controller issues one pull,push bearer for image and a pull bearer for
   release. Test grant lifetime with a full cold build. There is no refresh hook.
6. Image workers stay available for up to five minutes after successful exit.
   During reconciliation the controller checks the workflow's recorded agent
   against its EC2 worker and saved job binding, then copies the two bounded
   files over pinned SSH. It validates the receipt and SBOM hash and atomically
   publishes the directory. Only then may the release VM launch. Before activating
   its agent, the controller verifies main and workflow state, signs, checks
   again and mounts the release bundle. Missing or rejected evidence leaves
   release blocked. Cancel the affected run, inspect state and start a new
   checked push after resolving the issue. Never fabricate a missing receipt.

Run `python3 -B -m unittest discover -s environments/woodpecker-linux-runner`
and `make verify` from Platform. Inspect the production readiness, release
history, agent retirement and volume cleanup before considering cutover complete.
To stop new releases remove both Backend delivery classes from dispatch,
drain active jobs and revoke the dedicated forced-command key. Keep all
receipts and VM history for review.
