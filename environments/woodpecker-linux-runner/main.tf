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

variable "runner_task" {
  type        = string
  description = "Task requested by the trusted Woodpecker workflow"

  validation {
    condition     = contains(keys(local.task_capacity), var.runner_task)
    error_message = "Select checks, web-test, backend-test, backend-image or android-build."
  }
}

locals {
  task_capacity = {
    checks        = { instance_type = "t3.medium", disk_gib = 30 }
    web-test      = { instance_type = "m6i.large", disk_gib = 50 }
    backend-test  = { instance_type = "m6i.large", disk_gib = 50 }
    backend-image = { instance_type = "m6i.xlarge", disk_gib = 80 }
    android-build = { instance_type = "m6i.xlarge", disk_gib = 100 }
  }
  capacity = local.task_capacity[var.runner_task]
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
  instance_type                        = local.capacity.instance_type
  subnet_id                            = var.subnet_id
  associate_public_ip_address          = true
  vpc_security_group_ids               = [aws_security_group.runner.id]
  key_name                             = var.key_name
  instance_initiated_shutdown_behavior = "terminate"

  dynamic "credit_specification" {
    for_each = var.runner_task == "checks" ? [1] : []
    content {
      cpu_credits = "standard"
    }
  }

  metadata_options {
    http_tokens = "required"
  }

  root_block_device {
    volume_size           = local.capacity.disk_gib
    volume_type           = "gp3"
    encrypted             = true
    delete_on_termination = true
  }

  user_data = templatefile("${path.module}/bootstrap.sh", {
    runner_task = var.runner_task
  })
  tags = {
    Name       = "arteamis-woodpecker-linux-pilot"
    RunnerTask = var.runner_task
  }

  depends_on = [aws_vpc_security_group_egress_rule.runner, aws_vpc_security_group_ingress_rule.ssh]
}

output "id" { value = aws_instance.runner.id }
output "public_ip" { value = aws_instance.runner.public_ip }
