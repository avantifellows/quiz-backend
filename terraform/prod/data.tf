# Get default VPC
data "aws_vpc" "default" {
  default = true
}

# Get availability zones
data "aws_availability_zones" "available" {
  state = "available"
}

# Get default subnets (one per AZ) - these are the ones created automatically with default VPC
data "aws_subnets" "default" {
  filter {
    name   = "vpc-id"
    values = [data.aws_vpc.default.id]
  }

  filter {
    name   = "default-for-az"
    values = ["true"]
  }
}

# Get current AWS account ID
data "aws_caller_identity" "current" {}

# Get current region
data "aws_region" "current" {}

# MongoDB connection URI stored in AWS Secrets Manager
data "aws_secretsmanager_secret" "mongo_auth" {
  name = var.mongo_auth_secret_name
}
