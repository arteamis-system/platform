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

The launcher must enforce `MinCount=1`, `MaxCount=1`, IMDSv2, an encrypted
100 GiB gp3 root disk with `DeleteOnTermination`, and instance shutdown set
to `terminate`. It must tag the instance with the profile tags and the
Woodpecker queue task. Readiness, host-key verification, the private runner
credential files, and worker retirement are the responsibility of the
controller. Apply the policy and qualify an authorized dry run before
enabling the Windows queue.
