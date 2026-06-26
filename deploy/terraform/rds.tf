# Durable state lives in Postgres: runs, steps, and the llm_calls idempotency cache.
# The DB is not publicly reachable. Only the ECS task security group may reach 5432.

resource "random_password" "db" {
  length  = 24
  special = false # keep the password URL-safe so DATABASE_URL needs no escaping
}

resource "aws_db_subnet_group" "main" {
  name       = "${local.name}-db"
  subnet_ids = data.aws_subnets.default.ids
}

resource "aws_security_group" "db" {
  name        = "${local.name}-db"
  description = "Postgres - reachable only from Relay tasks"
  vpc_id      = data.aws_vpc.default.id

  ingress {
    description     = "Postgres from ECS tasks"
    from_port       = 5432
    to_port         = 5432
    protocol        = "tcp"
    security_groups = [aws_security_group.tasks.id]
  }

  egress {
    from_port   = 0
    to_port     = 0
    protocol    = "-1"
    cidr_blocks = ["0.0.0.0/0"]
  }
}

resource "aws_db_instance" "main" {
  identifier        = "${local.name}-db"
  engine            = "postgres"
  engine_version    = "16"
  instance_class    = var.db_instance_class
  allocated_storage = var.db_allocated_storage
  storage_type      = "gp3"

  db_name  = "relay"
  username = "relay"
  password = random_password.db.result

  db_subnet_group_name   = aws_db_subnet_group.main.name
  vpc_security_group_ids = [aws_security_group.db.id]
  publicly_accessible    = false
  multi_az               = false

  skip_final_snapshot = true # demo module; flip to false + set a snapshot id for prod
  deletion_protection = false
  apply_immediately   = true
}

# Full SQLAlchemy DSN, stored encrypted. ECS injects it into both services as a secret,
# so the password is never rendered into a task definition or the environment block.
resource "aws_ssm_parameter" "database_url" {
  name  = "/${local.name}/database_url"
  type  = "SecureString"
  value = "postgresql+psycopg2://relay:${random_password.db.result}@${aws_db_instance.main.address}:5432/relay"
}

# Optional LLM API key (live mode only; Claude, OpenAI, Gemini, …). Created always so
# the IAM grant is stable; holds a placeholder when running in mock mode.
resource "aws_ssm_parameter" "anthropic_api_key" {
  name  = "/${local.name}/anthropic_api_key"
  type  = "SecureString"
  value = var.anthropic_api_key != "" ? var.anthropic_api_key : "unset"
}
