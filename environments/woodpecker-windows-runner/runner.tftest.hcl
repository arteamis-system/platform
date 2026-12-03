mock_provider "aws" {
  mock_data "aws_ami" {
    defaults = {
      id               = "ami-0123456789abcdef0"
      root_device_name = "/dev/sda1"
    }
  }
  mock_data "aws_subnet" {
    defaults = { vpc_id = "vpc-0123456789abcdef0" }
  }
  mock_resource "aws_security_group" {
    defaults = { id = "sg-0123456789abcdef0" }
  }
}

variables {
  controller_ipv4_cidr = "192.0.2.4/32"
  vpc_id               = "vpc-0123456789abcdef0"
  subnet_ids           = ["subnet-0123456789abcdef0", "subnet-0123456789abcdef1"]
  ami_id               = "ami-0123456789abcdef0"
}

run "approved_runner_profile" {
  command = apply

  assert {
    condition = (output.windows_runner.region == "us-east-1" &&
      output.windows_runner.instance_type == "m6a.2xlarge" &&
      output.windows_runner.disk_gib == 100 && output.windows_runner.root_device == "/dev/sda1" &&
    output.windows_runner.ami == var.ami_id && toset(output.windows_runner.subnets) == var.subnet_ids)
    error_message = "The controller must receive the qualified Windows capacity and approved subnets."
  }

  assert {
    condition = (aws_vpc_security_group_ingress_rule.controller_ssh.cidr_ipv4 == var.controller_ipv4_cidr &&
      aws_vpc_security_group_ingress_rule.controller_ssh.from_port == 22 &&
    aws_vpc_security_group_ingress_rule.controller_ssh.to_port == 22)
    error_message = "The Windows SSH rule must admit only the controller address."
  }

  assert {
    condition = length([for rule in jsondecode(aws_iam_role_policy.controller.policy).Statement :
      rule.Sid if rule.Sid == "LaunchApprovedWindowsWorker" && (
        rule.Condition.StringEquals["ec2:MetadataHttpTokens"] == "required" &&
        rule.Condition.StringEquals["ec2:InstanceType"] == "m6a.2xlarge" &&
        rule.Condition.StringEquals["aws:RequestTag/RepoId"] == "7" &&
        rule.Condition.StringEquals["aws:RequestTag/Event"] == "manual"
    )]) == 1
    error_message = "Only manual Desktop workers with the qualified instance size and IMDSv2 may launch."
  }

  assert {
    condition = length([for rule in jsondecode(aws_iam_role_policy.controller.policy).Statement :
      rule.Sid if rule.Sid == "LaunchEncryptedRunnerDisk" && (
        rule.Condition.Bool["ec2:Encrypted"] == "true" &&
        rule.Condition.StringEquals["ec2:VolumeType"] == "gp3" &&
        rule.Condition.NumericEquals["ec2:VolumeSize"] == 100
    )]) == 1
    error_message = "The dispatcher policy must constrain EBS to the qualified encrypted gp3 disk."
  }
}

run "reject_wider_ssh_ingress" {
  command = plan

  variables { controller_ipv4_cidr = "192.0.2.0/24" }

  expect_failures = [var.controller_ipv4_cidr]
}

run "reject_subnets_outside_runner_vpc" {
  command = plan

  variables { vpc_id = "vpc-0123456789abcdef1" }

  expect_failures = [aws_security_group.worker]
}
