# Woodpecker on AWS

This deployment is independent of the legacy CloudFormation GitHub Actions runner pool. The Terraform server stack creates a dedicated VPC with one public subnet and an EC2 t3.small. Caddy serves the web UI and multiplexes gRPC over verified TLS on the same endpoint. The gRPC port is internal to the Docker network. SQLite state and Caddy certificates persist in Docker volumes on encrypted gp3. Back up Woodpecker data before replacing the EC2 host.

Run `terraform init`, `terraform validate` and `terraform plan` with a verified Singapore Amazon Linux 2023 AMI, one administrator IPv4 /32 and a dedicated SSH public key. Keep Terraform state in operator-controlled storage. Use the GitHub OAuth App settings for the URL being deployed, with callback path `/authorize`. Use a GitHub organization administrator as the first Woodpecker administrator.

After EC2 launch, copy Caddyfile, start-proxy.sh and start-server.sh to `/opt/woodpecker`. Run start-proxy.sh with the public host and verify `/__bootstrap` over HTTPS. Install an operator-provided `server.env` on the VM with mode 0600 and start the server. Set the canonical host with `WOODPECKER_HOST`, enable the GitHub forge with `WOODPECKER_GITHUB=true`, set OAuth client ID and secret, set `WOODPECKER_OPEN=false`, and configure the admin and agent secrets. Store the OAuth secret and agent credentials on the host outside Terraform state. Activate the pilot repository before any product repository. Use the installed server to register agents and obtain per-agent tokens.

The Linux pilot stack in [woodpecker-linux-runner](../woodpecker-linux-runner/) provisions one m6i.large in the same CI subnet. It terminates when its one workflow exits or when its 90-minute guest timer powers it off. The root EBS volume is deleted on termination. Populate the root-only `agent.env` on its VM after launch and run `run-agent.sh` there. The pilot workflow must explicitly match `qualification=linux-pilot`. Confirm powered-off instance state and root EBS cleanup on AWS. An independent AWS-side reaper and queue-driven provisioning remain separate work for unattended operation.

Run macOS packaging on a Mac with native ARM64 Node and the pinned Xcode/Metal toolchain. Constrain any local-backend agent to the pilot repository and trusted tags. Windows requires a Windows guest or VM with compatible tools. Woodpecker v3.21.0 publishes a Windows AMD64 agent. Qualification must verify execution before using it via emulation on Windows ARM64.

- [Woodpecker GitHub configuration](https://woodpecker-ci.org/docs/administration/configuration/forges/github)
- [Woodpecker agent configuration](https://woodpecker-ci.org/docs/administration/configuration/agent)
