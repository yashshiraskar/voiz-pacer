terraform {
  required_version = ">= 1.6.0"
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 5.0"
    }
  }
  # Configure encrypted S3 + DynamoDB state locking in production:
  # backend "s3" { ... }
}

provider "aws" {
  region = "ap-south-1" # Mumbai: RBI / DPDP Act 2023 India data residency
}

variable "vpc_id" { type = string }
variable "private_subnet_ids" { type = list(string) } # At least 2 AZs in ap-south-1
variable "ecr_image_uri" {
  type        = string
  description = "Immutable ECR image URI pinned by digest or release tag"
}
variable "vendor_api_key_secret_arn" {
  type        = string
  description = "Pre-populated Secrets Manager ARN for telephony vendor API key"
}
variable "alert_sns_topic_arn" { type = string }

# ---------------------------------------------------------------- KMS
resource "aws_kms_key" "pacer" {
  description             = "CMK for VOIZ Pacer RDS, SQS, and CloudWatch Logs"
  deletion_window_in_days = 30
  enable_key_rotation     = true
}

# ---------------------------------------------------------------- Network / SGs
resource "aws_security_group" "ecs_tasks" {
  name        = "voiz-pacer-ecs-tasks"
  description = "Outbound-only SG for VOIZ pacer Fargate tasks"
  vpc_id      = var.vpc_id

  egress {
    description = "HTTPS to VPC endpoints / vendor API and Postgres to RDS SG"
    from_port   = 443
    to_port     = 443
    protocol    = "tcp"
    cidr_blocks = ["0.0.0.0/0"]
  }
}

resource "aws_vpc_security_group_egress_rule" "ecs_to_rds" {
  security_group_id            = aws_security_group.ecs_tasks.id
  referenced_security_group_id = aws_security_group.db.id
  from_port                    = 5432
  to_port                      = 5432
  ip_protocol                  = "tcp"
}

resource "aws_security_group" "db" {
  name        = "voiz-pacer-db"
  description = "Allow Postgres ONLY from pacer ECS tasks"
  vpc_id      = var.vpc_id
}

resource "aws_vpc_security_group_ingress_rule" "db_from_ecs" {
  security_group_id            = aws_security_group.db.id
  referenced_security_group_id = aws_security_group.ecs_tasks.id
  from_port                    = 5432
  to_port                      = 5432
  ip_protocol                  = "tcp"
}

# ---------------------------------------------------------------- SQS + DLQ
resource "aws_sqs_queue" "dial_dlq" {
  name                      = "voiz-pacer-dial-dlq"
  message_retention_seconds = 1209600 # 14 days
  kms_master_key_id         = aws_kms_key.pacer.arn
}

resource "aws_sqs_queue" "dial_queue" {
  name                       = "voiz-pacer-dial-queue"
  visibility_timeout_seconds = 720 # > 600s max call duration + buffer
  message_retention_seconds  = 345600
  kms_master_key_id          = aws_kms_key.pacer.arn

  redrive_policy = jsonencode({
    deadLetterTargetArn = aws_sqs_queue.dial_dlq.arn
    maxReceiveCount     = 3
  })
}

# ---------------------------------------------------------------- RDS Postgres
resource "aws_db_subnet_group" "pacer" {
  name       = "voiz-pacer-db-subnets"
  subnet_ids = var.private_subnet_ids
}

resource "aws_db_parameter_group" "pacer_pg16" {
  name   = "voiz-pacer-pg16"
  family = "postgres16"

  parameter {
    name  = "rds.force_ssl"
    value = "1"
  }
}

resource "aws_db_instance" "pacer" {
  identifier                    = "voiz-pacer-db"
  engine                        = "postgres"
  engine_version                = "16"
  instance_class                = "db.t4g.small"
  allocated_storage             = 20
  max_allocated_storage         = 100
  db_name                       = "pacer"
  username                      = "pacer_admin"
  manage_master_user_password   = true # AWS-managed Secrets Manager secret
  master_user_secret_kms_key_id = aws_kms_key.pacer.arn
  db_subnet_group_name          = aws_db_subnet_group.pacer.name
  parameter_group_name          = aws_db_parameter_group.pacer_pg16.name
  vpc_security_group_ids        = [aws_security_group.db.id]

  publicly_accessible       = false
  multi_az                  = true
  storage_encrypted         = true
  kms_key_id                = aws_kms_key.pacer.arn
  backup_retention_period   = 14
  skip_final_snapshot       = false
  final_snapshot_identifier = "voiz-pacer-db-final"
  deletion_protection       = true
}

# ---------------------------------------------------------------- CloudWatch Logs
resource "aws_cloudwatch_log_group" "pacer" {
  name              = "/ecs/voiz-pacer"
  retention_in_days = 30
  kms_key_id        = aws_kms_key.pacer.arn
}

# ---------------------------------------------------------------- IAM (Split Roles)
data "aws_iam_policy_document" "ecs_assume" {
  statement {
    effect  = "Allow"
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["ecs-tasks.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "execution" {
  name               = "voiz-pacer-ecs-execution"
  assume_role_policy = data.aws_iam_policy_document.ecs_assume.json
}

resource "aws_iam_role_policy_attachment" "execution_managed" {
  role       = aws_iam_role.execution.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AmazonECSTaskExecutionRolePolicy"
}

resource "aws_iam_role_policy" "execution_secrets" {
  name = "voiz-pacer-read-secrets"
  role = aws_iam_role.execution.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect = "Allow"
        Action = ["secretsmanager:GetSecretValue"]
        Resource = [
          var.vendor_api_key_secret_arn,
          aws_db_instance.pacer.master_user_secret[0].secret_arn,
        ]
      },
      {
        Effect   = "Allow"
        Action   = ["kms:Decrypt"]
        Resource = [aws_kms_key.pacer.arn]
      }
    ]
  })
}

resource "aws_iam_role" "task" {
  name               = "voiz-pacer-task"
  assume_role_policy = data.aws_iam_policy_document.ecs_assume.json
}

resource "aws_iam_role_policy" "task_least_priv" {
  name = "voiz-pacer-task-least-privilege"
  role = aws_iam_role.task.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect = "Allow"
        Action = [
          "sqs:ReceiveMessage",
          "sqs:DeleteMessage",
          "sqs:SendMessage",
          "sqs:ChangeMessageVisibility",
          "sqs:GetQueueAttributes",
        ]
        Resource = [aws_sqs_queue.dial_queue.arn]
      },
      {
        Effect   = "Allow"
        Action   = ["kms:Decrypt", "kms:GenerateDataKey"]
        Resource = [aws_kms_key.pacer.arn]
      },
      {
        Effect   = "Allow"
        Action   = ["cloudwatch:PutMetricData"]
        Resource = ["*"]
        Condition = {
          StringEquals = { "cloudwatch:namespace" = "VOIZ/Pacer" }
        }
      }
    ]
  })
}

# ---------------------------------------------------------------- ECS
resource "aws_ecs_cluster" "voiz" {
  name = "voiz"
  setting {
    name  = "containerInsights"
    value = "enabled"
  }
}

resource "aws_ecs_task_definition" "pacer" {
  family                   = "voiz-pacer"
  requires_compatibilities = ["FARGATE"]
  network_mode             = "awsvpc"
  cpu                      = 512
  memory                   = 1024
  task_role_arn            = aws_iam_role.task.arn
  execution_role_arn       = aws_iam_role.execution.arn

  container_definitions = jsonencode([{
    name                   = "pacer"
    image                  = var.ecr_image_uri
    essential              = true
    readonlyRootFilesystem = true
    stopTimeout            = 120 # Max supported by Fargate; pair with task protection for 10m calls

    environment = [
      { name = "MAX_CONCURRENCY", value = "20" },    # 2 tasks x 20 = 40 trunk channels
      { name = "RATE_LIMIT_PER_MIN", value = "15" }, # 2 tasks x 15 = 30/min until Redis added
      { name = "RUN_SCHEDULER", value = "true" },
      { name = "DB_HOST", value = aws_db_instance.pacer.address },
      { name = "DB_NAME", value = "pacer" },
      { name = "SQS_QUEUE_URL", value = aws_sqs_queue.dial_queue.url },
    ]
    secrets = [
      { name = "DB_SECRET_JSON", valueFrom = aws_db_instance.pacer.master_user_secret[0].secret_arn },
      { name = "VENDOR_API_KEY", valueFrom = var.vendor_api_key_secret_arn },
    ]
    healthCheck = {
      command     = ["CMD-SHELL", "python -c \"import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=2)\""]
      interval    = 30
      timeout     = 5
      retries     = 3
      startPeriod = 15
    }
    logConfiguration = {
      logDriver = "awslogs"
      options = {
        awslogs-group         = aws_cloudwatch_log_group.pacer.name
        awslogs-region        = "ap-south-1"
        awslogs-stream-prefix = "pacer"
      }
    }
  }])
}

resource "aws_ecs_service" "pacer" {
  name                              = "voiz-pacer"
  cluster                           = aws_ecs_cluster.voiz.id
  task_definition                   = aws_ecs_task_definition.pacer.arn
  desired_count                     = 2 # Fixed HA across 2 AZs; NO CPU autoscaling
  launch_type                       = "FARGATE"
  health_check_grace_period_seconds = 30

  deployment_minimum_healthy_percent = 100
  deployment_maximum_percent         = 200

  deployment_circuit_breaker {
    enable   = true
    rollback = true
  }

  network_configuration {
    subnets          = var.private_subnet_ids
    security_groups  = [aws_security_group.ecs_tasks.id]
    assign_public_ip = false
  }
}

# ---------------------------------------------------------------- CloudWatch Alarms
resource "aws_cloudwatch_metric_alarm" "vendor_429_storm" {
  alarm_name          = "voiz-pacer-vendor-429-storm"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 2
  metric_name         = "Vendor429Count"
  namespace           = "VOIZ/Pacer"
  period              = 60
  statistic           = "Sum"
  threshold           = 10
  treat_missing_data  = "notBreaching"
  alarm_actions       = [var.alert_sns_topic_arn]
}

resource "aws_cloudwatch_metric_alarm" "dlq_non_empty" {
  alarm_name          = "voiz-pacer-dlq-messages"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 1
  metric_name         = "ApproximateNumberOfMessagesVisible"
  namespace           = "AWS/SQS"
  period              = 60
  statistic           = "Maximum"
  threshold           = 0
  dimensions          = { QueueName = aws_sqs_queue.dial_dlq.name }
  alarm_actions       = [var.alert_sns_topic_arn]
}

resource "aws_cloudwatch_metric_alarm" "out_of_window_breach" {
  alarm_name          = "voiz-pacer-out-of-window-dial"
  comparison_operator = "GreaterThanThreshold"
  evaluation_periods  = 1
  metric_name         = "OutOfWindowDialAttempt"
  namespace           = "VOIZ/Pacer"
  period              = 60
  statistic           = "Sum"
  threshold           = 0
  treat_missing_data  = "notBreaching"
  alarm_actions       = [var.alert_sns_topic_arn]
}
