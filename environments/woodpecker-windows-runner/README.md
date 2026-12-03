# Desktop Windows runner in AWS

The controller is in Singapore and the qualified Windows worker profile is in
`us-east-1`. This Terraform root has separate state. It creates the worker
security group and attaches a Windows-specific inline policy to the existing
controller role. It creates zero EC2 instances. Keep the Terraform state in
the Platform team's private state store.

Set `controller_ipv4_cidr` to the controller Elastic IP with `/32`. Set
`vpc_id` and `subnet_ids` to the approved US East network. Choose public
subnets with internet access and `m6a.2xlarge` capacity. Set `ami_id` to the
qualified Amazon Windows Server 2025 Full Base x64 AMI. The Terraform data
source checks the owner, Windows AMI name, architecture, availability, and
EBS backing. Pass a role name only if it differs from the existing default.

Run `terraform fmt -check`, `terraform init -input=false`, `terraform validate`,
and `terraform test` in this directory. The tests use the mocked AWS provider.
Review a plan with the AWS administrator identity and the approved inputs
before applying. `terraform output -json windows_runner` returns the settings
for the Windows launcher.

`launch.py` reads the Terraform profile and a task from Woodpecker's queue.
The task must belong to a manual Desktop Windows workflow on `main`. The
request specifies one EC2, IMDSv2, an encrypted 100 GiB gp3 root disk with
`DeleteOnTermination`, and guest shutdown set to `terminate`. It tags the
worker with the queue task, release channel, and pipeline attempt.

The bootstrap schedules guest shutdown, installs OpenSSH when needed, and
sends the Windows SSH public key through a short-lived conditional PUT in R2.
The upload URL has permission to write one unique object and requires
`If-None-Match: *`. The controller must retrieve the resulting public key
from R2 and pin that key before sending any runner credentials over SSH.
Keep the object until the URL expires, then clean it up. For a retry after a
timeout, reuse the same launch request and subnet so AWS can apply its client
token consistently.

To qualify the launch request, export the private `R2_CACHE_*` settings on
the controller, save the Terraform output to `profile.json`, and save a
matching queue entry from an operator-only queue API session to `task.json`.
Run the dry-run entry point using the controller's AWS identity.

```sh
uv run --no-project --isolated --with boto3 python launch.py \
  profile.json task.json "$WINDOWS_SUBNET_ID" "$CONTROLLER_SSH_PUBLIC_KEY_FILE"
```

For a manually started one-job native agent, add `ARTEAMIS_WINDOWS_RUNNER_CHANNEL`
and `ARTEAMIS_WINDOWS_RUNNER_PIPELINE` to its private `agent.env`. Copy the
values from `desktop_channel` and `desktop_pipeline` in the queue entry.

## Enable Windows dispatch on the controller

Deploy both runner directories as siblings in a versioned controller checkout.
Deploy `dispatch.py` from that same revision. Use a controller Python runtime
with `boto3` available. Keep the existing Woodpecker API token and `agent_endpoint`
in the dispatcher's private configuration. The Windows lifecycle runs under
the shared dispatcher lock when `windows_runner` is present.

| Key in `windows_runner` | Value |
| --- | --- |
| `directory` | Absolute path to `environments/woodpecker-windows-runner` in the controller checkout |
| `profile` | Private JSON file from `terraform output -json windows_runner` |
| `ssh_key`, `ssh_public_key` | Paths to the controller Ed25519 private and public key |
| `cache_env` | Private `.env` file with `R2_CACHE_*` values, one `key=value` per line |
| `agent_binary`, `agent_sha256` | Verified Windows AMD64 Woodpecker agent executable and its SHA-256 |
| `signing_script` | Optional private production PowerShell configuration for Authenticode and updater signing |

Apply the IAM policy and run the dry-run entry point with the controller's AWS
identity before enabling the Windows queue. Without a `signing_script`, the
controller only admits staging. Production also requires a successful
`release-preflight` in that pipeline. The controller waits for the pinned SSH
host key, installs the qualified toolchain once, and sends a scoped one-job
agent token. Signing configuration is transferred only on the production path.

During the first live staging run, confirm the exact job ID, both uploaded EXEs
in R2, the release of the Woodpecker agent registration, and deletion of the
EC2 root volume. The dispatcher keeps a private receipt in its `windows`
state subdirectory and records cleanup only after AWS confirms the volume no
longer exists. The controller has a 50-minute readiness deadline and retires a
worker by 170 minutes. The guest schedules shutdown at three hours as a fallback.
