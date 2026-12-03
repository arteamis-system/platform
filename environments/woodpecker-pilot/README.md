# Woodpecker on AWS

This deployment is independent of the legacy CloudFormation GitHub Actions runner pool. The Terraform server stack creates a dedicated VPC with one public subnet and an EC2 t3.small. Caddy serves the web UI and multiplexes gRPC over verified TLS on the same endpoint. The gRPC port is internal to the Docker network. SQLite state and Caddy certificates persist in Docker volumes on encrypted gp3. Back up Woodpecker data before replacing the EC2 host.

Run `terraform init`, `terraform validate` and `terraform plan` with a verified Singapore Amazon Linux 2023 AMI, one administrator IPv4 /32 and a dedicated SSH public key. Keep Terraform state in operator-controlled storage. Use the GitHub OAuth App settings for the URL being deployed, with callback path `/authorize`. Use a GitHub organization administrator as the first Woodpecker administrator.

After EC2 launch, copy Caddyfile, start-proxy.sh and start-server.sh to `/opt/woodpecker`. Run start-proxy.sh with the public host and verify `/__bootstrap` over HTTPS. Install an operator-provided `server.env` on the VM with mode 0600 and start the server. Set the canonical host with `WOODPECKER_HOST`, enable the GitHub forge with `WOODPECKER_GITHUB=true`, set OAuth client ID and secret, set `WOODPECKER_OPEN=false`, and configure the admin and agent secrets. Store the OAuth secret and agent credentials on the host outside Terraform state. Activate the pilot repository before any product repository. Use the installed server to register agents and obtain per-agent tokens.

The [Linux runner stack](../woodpecker-linux-runner/) provisions one VM in the CI subnet. A trusted workflow declares its `runner_task`. The launcher passes that name to Terraform, and Terraform selects compute and storage.

| Task | EC2 type | vCPU | RAM | Encrypted gp3 root |
| --- | --- | ---: | ---: | ---: |
| `checks` for formatting, lint and small checks | t3.medium | 2 | 4 GiB | 30 GiB |
| `web-test` for browser and coverage tests | m6i.xlarge | 4 | 16 GiB | 50 GiB |
| `backend-test` with services | m6i.large | 2 | 8 GiB | 50 GiB |
| `backend-image` for a container image build | m6i.xlarge | 4 | 16 GiB | 80 GiB |
| `android-build` for Gradle, SDK and NDK | m6i.xlarge | 4 | 16 GiB | 100 GiB |

```yaml
labels:
  qualification: linux-pilot
  platform: linux/amd64
  runner_task: android-build
```

The same task can use different container image versions. Its CPU, RAM and disk remain centrally maintained by the runner configuration. Record peak space, peak memory and build time on the first live runs, then adjust the sizing table. The runner requires both the pilot and task labels. Supply the root-only `agent.env` on its VM after launch. Upload build outputs and a checksum before the workflow exits. The agent accepts one workflow, then powers off. The 90-minute guest timer handles idle and failed runs. AWS terminates the instance on guest shutdown and deletes its root volume. Verify termination and EBS deletion after the canary.

The dispatcher runs on the Woodpecker EC2 instance through the systemd service and timer in the Linux runner directory. It reads the Woodpecker queue using the operator token, matches the approved repository and workflow class, and requests an EC2 instance with the matching profile in `capacity.json`. The EC2 role can launch only the approved worker classes and network resources. The dispatcher verifies the runner SSH key through the EC2 console output, delivers a per-agent Woodpecker token over private SSH, and limits the agent to its repository and event. Store the dispatcher configuration and API token in root-only files.

For a repository that opts into label-triggered checks, include `pull_request_metadata` in `repos.<repo-id>.class_events.<runner-class>` with the other permitted events. This setting applies to one runner class. The registered agent keeps the exact event label from the queue.

A worker receives one workflow. The guest deadline, dispatcher reconciliation, instance shutdown behavior and encrypted root disk deletion bound the worker lifetime. The dispatcher records the volume ID before work and independently checks that AWS no longer lists it once the instance exits. A canceled job that disappears from the queue frees its unassigned worker. The pilot allows two concurrent workers.

For compilation cache, `r2-cache.py` in the Linux runner directory restores an SHA-256-verified snapshot from a private Cloudflare R2 bucket into an empty local cache directory. A trusted writer replaces `cache/<target>/latest.tar.gz` in that bucket after the build. Each target holds one object. Pass the dedicated R2 endpoint and scope-limited credentials through the runner environment, and stop sccache before archiving its local directory.

Run macOS packaging on Mac mini 2 with native ARM64 Node and the pinned Xcode and Metal toolchain. Scope the native Desktop agents to the Desktop repository and manual runs on `main`.

Use one disposable Windows x64 EC2 instance for both MSVC targets. The tested profile uses Windows Server 2025 on `m6a.2xlarge` with 8 vCPUs, 32 GiB of RAM and a 100 GiB encrypted gp3 root volume. Run [install-windows-toolchain.ps1](../woodpecker-linux-runner/install-windows-toolchain.ps1) and check that `C:/ArteamisCI/toolchain.status` reads `ready`. The script installs the x64 and ARM64 tools and Clang for ARM64 assembly. Configure [run-windows-agent.ps1](../woodpecker-linux-runner/run-windows-agent.ps1) with the native Windows AMD64 agent and an ephemeral token. Keep compiler cache credentials in the runner's private `C:/ArteamisCI/r2-cache/.env`.

Run the `staging-windows` workflow on `main` and verify the SHA-256 of each EXE before ending the instance. Runtime tests need native Windows x64 and native Windows ARM64. Set `DeleteOnTermination` on the Windows root volume and set guest shutdown behavior to terminate. Verify both the instance and volume were removed after collecting the artifacts. Windows provisioning is explicit during qualification. The automatic dispatcher serves the Linux classes.

- [Woodpecker GitHub configuration](https://woodpecker-ci.org/docs/administration/configuration/forges/github)
- [Woodpecker agent configuration](https://woodpecker-ci.org/docs/administration/configuration/agent)
