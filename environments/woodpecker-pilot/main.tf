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
      Component = "woodpecker-pilot"
      ManagedBy = "terraform"
    }
  }
}

variable "admin_ipv4_cidr" {
  description = "One administrator IPv4 address"
  type        = string

  validation {
    condition     = can(cidrnetmask(var.admin_ipv4_cidr)) && endswith(var.admin_ipv4_cidr, "/32")
    error_message = "Use a single IPv4 address in /32 form."
  }
}

variable "admin_public_key" {
  type        = string
  description = "SSH public key for this deployment"
}

variable "ami_id" {
  type        = string
  description = "Verified Amazon Linux 2023 x86_64 AMI in Singapore"
}

resource "aws_vpc" "ci" {
  cidr_block           = "10.179.77.0/24"
  enable_dns_support   = true
  enable_dns_hostnames = true
  tags                 = { Name = "arteamis-woodpecker-ci" }
}

resource "aws_subnet" "public" {
  vpc_id     = aws_vpc.ci.id
  cidr_block = "10.179.77.0/25"
  tags       = { Name = "arteamis-woodpecker-ci-public" }
}

resource "aws_internet_gateway" "ci" {
  vpc_id = aws_vpc.ci.id
  tags   = { Name = "arteamis-woodpecker-ci" }
}

resource "aws_route_table" "public" {
  vpc_id = aws_vpc.ci.id

  route {
    cidr_block = "0.0.0.0/0"
    gateway_id = aws_internet_gateway.ci.id
  }
}

resource "aws_route_table_association" "public" {
  subnet_id      = aws_subnet.public.id
  route_table_id = aws_route_table.public.id
}

resource "aws_security_group" "server" {
  vpc_id      = aws_vpc.ci.id
  name        = "arteamis-woodpecker-server"
  description = "Woodpecker TLS and administrator SSH"
}

resource "aws_vpc_security_group_ingress_rule" "ssh" {
  security_group_id = aws_security_group.server.id
  cidr_ipv4         = var.admin_ipv4_cidr
  ip_protocol       = "tcp"
  from_port         = 22
  to_port           = 22
}

resource "aws_vpc_security_group_ingress_rule" "web" {
  for_each = toset(["80", "443"])

  security_group_id = aws_security_group.server.id
  cidr_ipv4         = "0.0.0.0/0"
  ip_protocol       = "tcp"
  from_port         = tonumber(each.value)
  to_port           = tonumber(each.value)
}

resource "aws_vpc_security_group_egress_rule" "server" {
  security_group_id = aws_security_group.server.id
  cidr_ipv4         = "0.0.0.0/0"
  ip_protocol       = "-1"
}

resource "aws_key_pair" "admin" {
  key_name   = "arteamis-woodpecker-admin"
  public_key = var.admin_public_key
}

resource "aws_iam_role" "server_ssm" {
  name = "arteamis-woodpecker-ssm"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "ec2.amazonaws.com" }
      Action    = "sts:AssumeRole"
    }]
  })
}

resource "aws_iam_role_policy_attachment" "server_ssm" {
  role       = aws_iam_role.server_ssm.name
  policy_arn = "arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore"
}

resource "aws_iam_instance_profile" "server_ssm" {
  name = "arteamis-woodpecker-ssm"
  role = aws_iam_role.server_ssm.name
}

resource "aws_instance" "server" {
  ami                         = var.ami_id
  instance_type               = "t3.small"
  associate_public_ip_address = false
  subnet_id                   = aws_subnet.public.id
  vpc_security_group_ids      = [aws_security_group.server.id]
  key_name                    = aws_key_pair.admin.key_name
  iam_instance_profile        = aws_iam_instance_profile.server_ssm.name

  credit_specification {
    cpu_credits = "standard"
  }

  metadata_options {
    http_tokens = "required"
  }

  root_block_device {
    volume_size           = 24
    volume_type           = "gp3"
    encrypted             = true
    delete_on_termination = true
  }

  # EC2 reports a public address after the separately managed Elastic IP is attached.
  lifecycle {
    ignore_changes = [associate_public_ip_address]
  }

  user_data = file("${path.module}/bootstrap.sh")
  tags      = { Name = "arteamis-woodpecker-server" }
}

resource "aws_eip" "server" {
  domain   = "vpc"
  instance = aws_instance.server.id
  tags     = { Name = "arteamis-woodpecker-server" }

  depends_on = [aws_route_table_association.public]
}

output "server_id" {
  value = aws_instance.server.id
}

output "public_ip" {
  value = aws_eip.server.public_ip
}
