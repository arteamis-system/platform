variable "dispatcher_public_key" {
  type        = string
  description = "Public key of the dispatcher on the Woodpecker EC2 host"
}

resource "aws_key_pair" "dispatcher" {
  key_name   = "arteamis-woodpecker-dispatcher"
  public_key = var.dispatcher_public_key
}

resource "aws_security_group" "workers" {
  name        = "arteamis-woodpecker-workers"
  vpc_id      = aws_vpc.ci.id
  description = "Ephemeral workers reached over private SSH from the dispatcher"
}

resource "aws_vpc_security_group_ingress_rule" "worker_ssh" {
  security_group_id            = aws_security_group.workers.id
  referenced_security_group_id = aws_security_group.server.id
  ip_protocol                  = "tcp"
  from_port                    = 22
  to_port                      = 22
}

resource "aws_vpc_security_group_egress_rule" "worker" {
  security_group_id = aws_security_group.workers.id
  cidr_ipv4         = "0.0.0.0/0"
  ip_protocol       = "-1"
}

locals {
  dispatcher_ec2 = "arn:aws:ec2:ap-southeast-1:779035457064"
  worker_sizes   = distinct([for profile in values(jsondecode(file("${path.module}/../woodpecker-linux-runner/capacity.json"))) : profile.instance_type])
  worker_identity = {
    "ec2:ResourceTag/Component"  = "woodpecker-queue"
    "ec2:ResourceTag/Dispatcher" = "arteamis-aws"
  }
}

resource "aws_iam_role_policy" "dispatcher" {
  name = "arteamis-woodpecker-worker-dispatch"
  role = aws_iam_role.server_ssm.name
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid       = "InspectRegionalEC2"
        Effect    = "Allow"
        Action    = ["ec2:DescribeInstances", "ec2:DescribeVolumes"]
        Resource  = "*"
        Condition = { StringEquals = { "aws:RequestedRegion" = "ap-southeast-1" } }
      },
      {
        Sid    = "ChooseApprovedLaunchResources"
        Effect = "Allow"
        Action = ["ec2:RunInstances"]
        Resource = [
          "arn:aws:ec2:ap-southeast-1::image/${var.ami_id}",
          "${local.dispatcher_ec2}:subnet/${aws_subnet.public.id}",
          "${local.dispatcher_ec2}:security-group/${aws_security_group.workers.id}",
          "${local.dispatcher_ec2}:key-pair/${aws_key_pair.dispatcher.key_name}",
          "${local.dispatcher_ec2}:network-interface/*",
        ]
      },
      {
        Sid      = "LaunchEncryptedWorkerDisks"
        Effect   = "Allow"
        Action   = ["ec2:RunInstances"]
        Resource = "${local.dispatcher_ec2}:volume/*"
        Condition = {
          Bool                  = { "ec2:Encrypted" = "true" }
          StringEquals          = { "ec2:VolumeType" = "gp3" }
          NumericLessThanEquals = { "ec2:VolumeSize" = 100 }
        }
      },
      {
        Sid      = "LaunchNamedWorkersOnly"
        Effect   = "Allow"
        Action   = ["ec2:RunInstances"]
        Resource = "${local.dispatcher_ec2}:instance/*"
        Condition = { StringEquals = {
          "ec2:InstanceType"          = local.worker_sizes
          "ec2:MetadataHttpTokens"    = "required"
          "aws:RequestTag/Component"  = "woodpecker-queue"
          "aws:RequestTag/Dispatcher" = "arteamis-aws"
        } }
      },
      {
        Sid       = "TagNewWorkers"
        Effect    = "Allow"
        Action    = ["ec2:CreateTags"]
        Resource  = "${local.dispatcher_ec2}:instance/*"
        Condition = { StringEquals = { "ec2:CreateAction" = "RunInstances" } }
      },
      {
        Sid       = "ManageTaggedWorkers"
        Effect    = "Allow"
        Action    = ["ec2:GetConsoleOutput", "ec2:TerminateInstances"]
        Resource  = "${local.dispatcher_ec2}:instance/*"
        Condition = { StringEquals = local.worker_identity }
      },
      {
        Sid      = "MarkWorkerStarted"
        Effect   = "Allow"
        Action   = ["ec2:CreateTags"]
        Resource = "${local.dispatcher_ec2}:instance/*"
        Condition = {
          StringEquals                = local.worker_identity
          "ForAllValues:StringEquals" = { "aws:TagKeys" = ["AgentStarted"] }
        }
      }
    ]
  })
}

output "dispatcher_worker_group_id" {
  value = aws_security_group.workers.id
}
