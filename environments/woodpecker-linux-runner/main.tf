terraform {
  required_version = ">= 1.9"
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 5.60"
    }
  }
}

provider "aws" {
  region              = "ap-southeast-1"
  allowed_account_ids = ["779035457064"]
  default_tags {
    tags = {
      Project   = "arteamis-ci"
      Component = "woodpecker-linux-runner"
      ManagedBy = "terraform"
    }
  }
}

variable "subnet_id" { type = string }
variable "key_name" { type = string }
variable "ami_id" { type = string }
variable "admin_ipv4_cidr" {
  type = string

  validation {
    condition     = can(cidrnetmask(var.admin_ipv4_cidr)) && endswith(var.admin_ipv4_cidr, "/32")
    error_message = "Use a single IPv4 address in /32 form."
  }
}

variable "runner_profile" {
  type        = string
  default     = "standard"
  description = "Resource profile requested by the trusted Woodpecker workflow"

  validation {
    condition     = contains(["standard", "disk-heavy", "compute-heavy"], var.runner_profile)
    error_message = "Select standard, disk-heavy or compute-heavy."
  }
}

locals {
  profiles = {
    standard      = { instance_type = "m6i.large", disk_gib = 50 }
    disk-heavy    = { instance_type = "m6i.large", disk_gib = 100 }
    compute-heavy = { instance_type = "m6i.xlarge", disk_gib = 100 }
  }
  profile = local.profiles[var.runner_profile]
}

data "aws_subnet" "ci" {
  id = var.subnet_id
}

resource "aws_security_group" "runner" {
  vpc_id      = data.aws_subnet.ci.vpc_id
  name        = "arteamis-woodpecker-linux-pilot"
  description = "Runner egress and administrator setup"
}

resource "aws_vpc_security_group_ingress_rule" "ssh" {
  security_group_id = aws_security_group.runner.id
  cidr_ipv4         = var.admin_ipv4_cidr
  ip_protocol       = "tcp"
  from_port         = 22
  to_port           = 22
}

resource "aws_vpc_security_group_egress_rule" "runner" {
  security_group_id = aws_security_group.runner.id
  cidr_ipv4         = "0.0.0.0/0"
  ip_protocol       = "-1"
}

resource "aws_instance" "runner" {
  ami                                  = var.ami_id
  instance_type                        = local.profile.instance_type
  subnet_id                            = var.subnet_id
  associate_public_ip_address          = true
  vpc_security_group_ids               = [aws_security_group.runner.id]
  key_name                             = var.key_name
  instance_initiated_shutdown_behavior = "terminate"

  metadata_options {
    http_tokens = "required"
  }

  root_block_device {
    volume_size           = local.profile.disk_gib
    volume_type           = "gp3"
    encrypted             = true
    delete_on_termination = true
  }

  user_data = templatefile("${path.module}/bootstrap.sh", {
    runner_profile = var.runner_profile
  })
  tags = {
    Name          = "arteamis-woodpecker-linux-pilot"
    RunnerProfile = var.runner_profile
  }

  depends_on = [aws_vpc_security_group_egress_rule.runner, aws_vpc_security_group_ingress_rule.ssh]
}

output "id" { value = aws_instance.runner.id }
output "public_ip" { value = aws_instance.runner.public_ip }
