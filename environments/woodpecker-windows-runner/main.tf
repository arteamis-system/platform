terraform {
  required_version = ">= 1.9"
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 5.60"
    }
  }
}

locals {
  region        = "us-east-1"
  account_id    = "779035457064"
  ec2_arn       = "arn:aws:ec2:${local.region}:${local.account_id}"
  instance_type = "m6a.2xlarge"
  disk_gib      = 100
  worker_tags = {
    Project    = "arteamis-ci"
    Component  = "woodpecker-windows"
    Dispatcher = "arteamis-aws"
    RunnerTask = "desktop-windows"
    RepoId     = "7"
    Event      = "manual"
  }
}

provider "aws" {
  region              = local.region
  allowed_account_ids = [local.account_id]

  default_tags {
    tags = {
      Project   = "arteamis-ci"
      Component = "woodpecker-windows"
      ManagedBy = "terraform"
    }
  }
}

variable "controller_role_name" {
  type        = string
  description = "Existing Woodpecker controller role in the same AWS account"
  default     = "arteamis-woodpecker-ssm"
}

variable "controller_ipv4_cidr" {
  type        = string
  description = "Public Elastic IP of the Woodpecker controller as an IPv4 /32"

  validation {
    condition     = can(cidrnetmask(var.controller_ipv4_cidr)) && endswith(var.controller_ipv4_cidr, "/32")
    error_message = "Use the controller's single IPv4 address with a /32 prefix."
  }
}

variable "vpc_id" {
  type        = string
  description = "Existing VPC for the Windows workers in us-east-1"
}

variable "subnet_ids" {
  type        = set(string)
  description = "Approved public Windows runner subnets in the VPC"

  validation {
    condition     = length(var.subnet_ids) > 0
    error_message = "Provide at least one Windows runner subnet."
  }
}

variable "ami_id" {
  type        = string
  description = "Pinned Amazon Windows Server 2025 Base AMI in us-east-1"
}

data "aws_ami" "windows" {
  owners = ["amazon"]

  filter {
    name   = "image-id"
    values = [var.ami_id]
  }
  filter {
    name   = "name"
    values = ["Windows_Server-2025-English-Full-Base-*"]
  }
  filter {
    name   = "architecture"
    values = ["x86_64"]
  }
  filter {
    name   = "root-device-type"
    values = ["ebs"]
  }
  filter {
    name   = "state"
    values = ["available"]
  }
}

data "aws_subnet" "worker" {
  for_each = var.subnet_ids
  id       = each.value
}

resource "aws_security_group" "worker" {
  vpc_id      = var.vpc_id
  name        = "arteamis-woodpecker-windows-workers"
  description = "Ephemeral Windows runners reached over SSH from Woodpecker"

  lifecycle {
    precondition {
      condition     = alltrue([for subnet in data.aws_subnet.worker : subnet.vpc_id == var.vpc_id])
      error_message = "All runner subnets must belong to the Windows runner VPC."
    }
  }
}

resource "aws_vpc_security_group_ingress_rule" "controller_ssh" {
  security_group_id = aws_security_group.worker.id
  cidr_ipv4         = var.controller_ipv4_cidr
  ip_protocol       = "tcp"
  from_port         = 22
  to_port           = 22
}

resource "aws_vpc_security_group_egress_rule" "worker" {
  security_group_id = aws_security_group.worker.id
  cidr_ipv4         = "0.0.0.0/0"
  ip_protocol       = "-1"
}

resource "aws_iam_role_policy" "controller" {
  name = "arteamis-woodpecker-windows-dispatch"
  role = var.controller_role_name
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "InspectWindowsRegion"
        Effect    = "Allow"
        Action    = ["ec2:DescribeInstances", "ec2:DescribeVolumes"]
        Resource  = "*"
        Condition = { StringEquals = { "aws:RequestedRegion" = local.region } }
      },
      {
        Sid    = "UseApprovedWindowsLaunchResources"
        Effect = "Allow"
        Action = "ec2:RunInstances"
        Resource = concat([
          "arn:aws:ec2:${local.region}::image/${data.aws_ami.windows.id}",
          "${local.ec2_arn}:security-group/${aws_security_group.worker.id}",
          "${local.ec2_arn}:network-interface/*",
        ], [for subnet in sort(tolist(var.subnet_ids)) : "${local.ec2_arn}:subnet/${subnet}"])
      },
      {
        Sid      = "LaunchEncryptedRunnerDisk"
        Effect   = "Allow"
        Action   = "ec2:RunInstances"
        Resource = "${local.ec2_arn}:volume/*"
        Condition = {
          Bool          = { "ec2:Encrypted" = "true" }
          StringEquals  = { "ec2:VolumeType" = "gp3" }
          NumericEquals = { "ec2:VolumeSize" = local.disk_gib }
        }
      },
      {
        Sid      = "LaunchApprovedWindowsWorker"
        Effect   = "Allow"
        Action   = "ec2:RunInstances"
        Resource = "${local.ec2_arn}:instance/*"
        Condition = { StringEquals = merge({
          "ec2:InstanceType"       = local.instance_type
          "ec2:MetadataHttpTokens" = "required"
        }, { for key, value in local.worker_tags : "aws:RequestTag/${key}" => value }) }
      },
      {
        Sid       = "TagWindowsWorkersDuringLaunch"
        Effect    = "Allow"
        Action    = "ec2:CreateTags"
        Resource  = "${local.ec2_arn}:instance/*"
        Condition = { StringEquals = { "ec2:CreateAction" = "RunInstances" } }
      },
      {
        Sid       = "ReadConsoleAndTerminateTaggedWorkers"
        Effect    = "Allow"
        Action    = ["ec2:GetConsoleOutput", "ec2:TerminateInstances"]
        Resource  = "${local.ec2_arn}:instance/*"
        Condition = { StringEquals = { for key, value in local.worker_tags : "ec2:ResourceTag/${key}" => value } }
      },
      {
        Sid      = "MarkObservedAgentStartup"
        Effect   = "Allow"
        Action   = "ec2:CreateTags"
        Resource = "${local.ec2_arn}:instance/*"
        Condition = {
          StringEquals                = { for key, value in local.worker_tags : "ec2:ResourceTag/${key}" => value }
          "ForAllValues:StringEquals" = { "aws:TagKeys" = ["AgentStarted"] }
        }
      },
    ]
  })
}

output "windows_runner" {
  description = "Windows capacity and approved network settings for the controller"
  value = {
    region         = local.region
    ami            = data.aws_ami.windows.id
    instance_type  = local.instance_type
    root_device    = data.aws_ami.windows.root_device_name
    disk_gib       = local.disk_gib
    vpc            = var.vpc_id
    subnets        = sort(tolist(var.subnet_ids))
    security_group = aws_security_group.worker.id
    tags           = local.worker_tags
  }
}
